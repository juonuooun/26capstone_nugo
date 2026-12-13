#!/usr/bin/env python3
"""NUGO 방문자 응대 흐름 (v3: 실시간 세션 + 직접 응대).

초인종 → "누구세요?" → 방문 목적 분류 → 유형별 응대 → 방문 기록 저장

방문 유형(type)          카테고리(category)       응대
registered_mail 등기    delivery               재실: 수취인 확인 → 일치 시 사용자 개입 요청 / 부재: 재방문 요청
parcel 택배             delivery               재실 여부와 상관없이 "문 앞에 놓아 주세요"
food_delivery 음식배달   delivery               재실 여부와 상관없이 "문 앞에 놓아 주세요"
inspection 점검          reservation_service    재실: 사용자 개입 요청 / 부재: 안내문 요청
general 일반 방문        general                AI가 대화하며 판단 (필요 시 재실이면 개입 요청)
risk_unknown 위험·미확인 risk_unknown           AI가 거절 + 사용자에게 즉시 알림

* 실시간 세션·직접 응대·푸시 알림은 nugo_session.py가 Firestore와 주고받습니다.
  - AI 응대 중 언제든 PWA에서 takeover 요청이 오면 AI 응대를 멈추고 직접 응대로 전환
  - 직접 응대 중: 방문자 STT는 계속, PWA가 보낸 문장은 TTS로 재생, 60초 무조작 시 자동 종료

nugo_gemini_voice.py(STT/TTS/녹음 함수)와 firebase_store.py가 같은 폴더에 있어야 합니다.
"""
import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import requests
from gpiozero import Button
from dotenv import load_dotenv
from google import genai
from google.genai import types

from firebase_store import get_store
from nugo_session import KST, TakeoverRequested, NullSession, find_today_schedules, init_live, open_session
from nugo_gemini_voice import (
    ASSISTANT_DIR,
    AUDIO_DEVICE,
    ENV_FILE,
    GEMINI_TIMEOUT_MS,
    INPUT_WAV,
    MODEL_NAME,
    RECORD_SECONDS,
    STT_URL,
    TTS_WAV,
    convert_mp3_to_wav,
    recognize_speech,
    require_program,
    synthesize_speech,
)

# ───────────────────────── 파일 경로 ─────────────────────────
CACHE_DIR = ASSISTANT_DIR / "tts_cache"
LATEST_FRAME = Path("/dev/shm/nugo_latest.jpg")   # delivery_monitor가 1초마다 저장하는 최신 장면
VISIT_FLAG = Path("/dev/shm/nugo_visit_active")   # 대화 중 표시 파일
VISIT_PHOTO_DIR = ASSISTANT_DIR / "visitor_photos"

# ───────────────────────── 응대 설정 ─────────────────────────
GENERAL_MAX_TURNS = 3          # 일반 방문자와 AI가 주고받는 최대 턴 수
INTERVENTION_TIMEOUT_SEC = 20  # 사용자 개입 요청 후 기다리는 시간(초)
USER_IDLE_TIMEOUT_SEC = 60     # 직접 응대 중 사용자가 아무것도 보내지 않으면 자동 종료(초)
DEFAULT_VOICE_GENDER = "male"  # 앱에서 선택하지 않았을 때 기본 목소리
GEMINI_VISIT_TIMEOUT_MS = 10000  # 방문 응대 중 Gemini 응답을 기다리는 최대 시간(밀리초). 서버 최소값이 10초
GEMINI_COOLDOWN_SEC = 60       # Gemini가 시간 초과·혼잡·한도 초과면 이 시간 동안은 부르지 않고 기본 응대

# 말 끝 감지(VAD): 고정 5초 대신 말이 끝나면 바로 인식
VAD_FRAME_MS = 30
VAD_START_TIMEOUT_SEC = 6.0    # 이 시간 안에 말을 시작하지 않으면 '말 없음'
VAD_END_SILENCE_SEC = 0.8      # 말하다가 이만큼 조용하면 말이 끝난 것으로 판단
VAD_MAX_SEC = 12.0             # 한 번에 최대 녹음 길이
VAD_MIN_RMS = float(os.getenv("NUGO_VAD_MIN_RMS") or 400)  # 이보다 작은 소리는 무조건 침묵(마이크에 맞춰 조정)
VAD_NOISE_MULT = 2.5           # 주변 소음보다 이 배수 이상 커야 말소리로 판단

# 직접 응대 빠른 문구: 시작할 때 미리 음성을 만들어 두면 누르는 즉시 재생됨
# (PWA가 settings/current.quickPhrases 배열에 저장하면 그 문구도 함께 준비)
QUICK_PHRASES = (
    "잠시만요",
    "네?",
    "한 번만 다시 말씀해 주세요",
    "지금은 나가기 어렵습니다. 죄송합니다",
)
PHRASE_REFRESH_SEC = 30   # 앱에서 추가한 사용자 문구를 이 주기로 확인해 미리 음성을 만들어 둠

# 초인종 효과음: ~/assistant/dingdong.wav가 있으면 그 파일, 없으면 기본 '딩동'을 만들어 사용
DINGDONG_CUSTOM = Path.home() / "assistant" / "dingdong.wav"

# 키워드로 먼저 빠르게 분류합니다(위에서부터 순서대로 검사). 해당 없으면 Gemini가 판단합니다.
KEYWORDS = (
    ("registered_mail", ("등기", "우체국", "내용증명", "우편")),
    ("installation", ("설치", "설치기사", "설치 기사")),
    ("repair", ("수리", "고치러", "수선", "A/S", "에이에스")),
    ("inspection", ("점검", "검침", "가스", "소독", "계량기")),
    ("parcel", ("음식", "배민", "배달의민족", "요기요", "쿠팡이츠", "주문하신", "배달")),
    ("parcel", ("택배", "배송", "쿠팡", "로젠", "한진", "대한통운", "롯데")),
)

# 내부 판단 유형 → 방문기록에 저장하는 7가지 유형
DISPLAY_TYPE = {
    "installation": "installation",
    "inspection": "inspection",
    "repair": "repair",
    "general": "general",
    "registered_mail": "registered_mail",
    "parcel": "parcel",
    "food_delivery": "parcel",       # 음식 배달도 문 앞에 놓고 가는 배송이라 택배에 포함
    "risk_unknown": "unknown_type",  # 위험·미확인은 유형 확인 필요로 기록하고 riskAlert로 구분
    "unclear": "unknown_type",
}
TYPE_LABEL = {
    "installation": "설치",
    "inspection": "점검",
    "repair": "수리",
    "general": "일반 방문",
    "registered_mail": "등기 우편",
    "parcel": "택배",
    "unknown_type": "유형 확인 필요",
}
CATEGORY = {
    "installation": "reservation_service",
    "inspection": "reservation_service",
    "repair": "reservation_service",
    "general": "general",
    "registered_mail": "delivery",
    "parcel": "delivery",
    "unknown_type": "unknown",
}
VALID_TYPES = {"registered_mail", "parcel", "food_delivery", "inspection",
               "installation", "repair", "general", "risk_unknown"}


def display_type(internal: str) -> str:
    return DISPLAY_TYPE.get(internal, "unknown_type")
# ───────────────────────── 안내 문구 ─────────────────────────
# 재실/부재를 직접 드러내지 않는 간접적·중립적 표현을 사용합니다.
MSG_WHO = "누구세요?"
REPROMPTS = ("네?", "다시 한번 말씀해 주세요.")  # 1차, 2차 재질문
MSG_FAIL = "확인이 어려워 방문 기록만 남기겠습니다."
MSG_LEAVE_ITEM = "문 앞에 놓아 주시면 됩니다. 감사합니다."
MSG_ASK_NAME = "수취인 성함을 말씀해 주세요."
MSG_MATCHED = "확인되었습니다. 잠시만 기다려 주세요."
MSG_MISMATCH = "수취인 확인이 어렵습니다. 재배달 부탁드립니다."
MSG_MAIL_REVISIT = "지금은 직접 수령이 어렵습니다. 다음에 다시 방문 부탁드립니다."
MSG_WAIT = "아, 잠시만 기다려 주세요."
MSG_INSPECTION_AWAY = "지금은 점검이 어려울 것 같아요. 방문 안내문 남겨주시면 감사하겠습니다."
MSG_SERVICE_AWAY = "지금은 나가기 어려울 것 같습니다. 방문 안내문 남겨 주시면 감사하겠습니다."
MSG_NO_RESPONSE = "지금은 직접 응대하기 어렵습니다. 다음에 다시 방문 부탁드립니다."
MSG_GENERAL_AWAY = "알겠습니다. 그런데 지금은 나가기 어려울 것 같습니다. 죄송합니다."
MSG_RISK = "죄송하지만 지금은 응대가 어렵습니다. 용건이 있으시면 다음에 다시 방문해 주세요."
MSG_RISK_PROBE = "실례지만 어디서 오셨는지, 어떤 용건이신지 말씀해 주시겠어요?"
FIXED_MESSAGES = (
    MSG_WHO, *REPROMPTS, MSG_FAIL, MSG_LEAVE_ITEM, MSG_ASK_NAME, MSG_MATCHED,
    MSG_MISMATCH, MSG_MAIL_REVISIT, MSG_WAIT, MSG_INSPECTION_AWAY,
    MSG_NO_RESPONSE, MSG_GENERAL_AWAY, MSG_RISK, MSG_RISK_PROBE,
)

# ───────────────────────── Gemini 지시문 ─────────────────────────
CLASSIFY_INSTRUCTION = """너는 현관 AI 응대 '누고'다. 방문자가 "누구세요?"에 답한 말을 보고 JSON만 출력해.
형식: {"type": "...", "summary": "방문 목적 한 줄 요약", "reply": "...", "action": "...", "threat": false}
type 값:
- registered_mail: 등기, 우편, 우체국, 내용증명
- parcel: 택배, 물품 배송, 음식 배달
- inspection: 가스·전기·수도 검침, 안전점검, 소독 등 점검 목적
- installation: 가전·인터넷·설비 등을 새로 설치하러 온 경우
- repair: 고장 난 것을 고치러 온 경우(수리, A/S)
- general: 지인, 이웃, 관리사무소 등 그 밖의 일반 방문
- risk_unknown: 위협·욕설, 문을 열라고 강요, 신원·용건을 물어도 대답을 피하는 등 분명히 수상한 경우만
- unclear: 말이 너무 짧거나 잘려서 무슨 말인지 알아들을 수 없는 경우
신원이나 용건을 아직 말하지 않았을 뿐이면("저예요", "안녕하세요", "계세요?", "안에 계세요?", "잠깐 얘기 좀") risk_unknown이 아니라
general + action=continue로 하고, reply로 어디서 오셨는지·어떤 용건인지 정중히 물어.
threat: 위협·욕설·강요가 실제로 있으면 true, 아니면 false.
type이 general일 때만 reply와 action을 채워(다른 type이면 빈 문자열).
- reply: 방문자에게 할 말. 1~2문장의 자연스러운 존댓말로, 실제 사람이 인터폰으로 말하듯 짧게.
- action: continue(용건이 불분명해 짧게 한 번 더 물음) / end(용건 파악, 정중히 마무리) / request_user(집주인이 직접 판단하거나 만나야 하는 일: 지인 방문, 견적·상담, 물건 직접 전달, 이웃 간 협의 등)
- 집이 비어 있다는 것을 절대 드러내지 마("전달해 드릴게요", "집에 아무도 없어요", "나중에 연락드릴게요" 금지).
  집 안에 사람이 있는 것처럼 자연스럽게 말해도 되지만, 문을 열어 주거나 나가겠다고 약속하지 마.
- 너는 이 집에 사는 사람처럼 말해. "집주인", "주인분", "전달", "알려 드릴게요"처럼 제3자를 거치는 말은 쓰지 마.
- action=request_user일 때 reply는 "네, 잠시만 기다려 주세요."처럼 짧은 대기 멘트만.
- 용건이 파악되었고 집주인이 직접 나설 일이 아니면 action=end. "알겠습니다. 그런데 지금은 나가기 어려울 것 같습니다. 죄송합니다."처럼 정중히 마무리.
- 신원이나 용건이 아직 불분명하면 action=continue, 어디서 오셨는지·어떤 용건인지 짧게 한 번 더 물어.
"""

GENERAL_INSTRUCTION = """너는 현관 AI 응대 '누고'다. 일반 방문자와 대화 중이다. 아래 대화를 보고 JSON만 출력해.
형식: {"reply": "방문자에게 할 말", "action": "continue 또는 end 또는 request_user", "summary": "방문 내용 한 줄 요약"}
규칙:
- reply는 1~2문장의 자연스러운 존댓말로, 실제 사람이 인터폰으로 말하듯 짧게.
- 집이 비어 있다는 것을 절대 드러내지 마("전달해 드릴게요", "집에 아무도 없어요", "나중에 연락드릴게요" 금지).
  집 안에 사람이 있는 것처럼 자연스럽게 말해도 되지만, 문을 열어 주거나 나가겠다고 약속하지 마.
- 너는 이 집에 사는 사람처럼 말해. "집주인", "주인분", "전달", "알려 드릴게요"처럼 제3자를 거치는 말은 쓰지 마.
- action=request_user일 때 reply는 "네, 잠시만 기다려 주세요."처럼 짧은 대기 멘트만.
- 용건이 파악되었고 집주인이 직접 나설 일이 아니면 action=end. "알겠습니다. 그런데 지금은 나가기 어려울 것 같습니다. 죄송합니다."처럼 정중히 마무리.
- 집주인이 직접 판단하거나 만나야 하는 일(지인 방문, 물건 직접 전달, 이웃 간 협의 등)이면 action=request_user.
- 신원이나 용건이 아직 불분명하면 action=continue, 어디서 오셨는지·어떤 용건인지 짧게 한 번 더 물어."""

# ───────────────────────── 음성 출력 ─────────────────────────
class Voice:
    """ElevenLabs 음성 재생. 고정 안내 문구는 파일로 저장해 두고 재사용합니다(크레딧·대기시간 절약)."""

    def __init__(self, eleven_key: str, voice_ids: dict, ffmpeg: str, aplay: str) -> None:
        self.eleven_key = eleven_key
        self.voice_ids = voice_ids  # {"male": "...", "female": "..."}
        self.ffmpeg = ffmpeg
        self.aplay = aplay
        self.gender = DEFAULT_VOICE_GENDER
        self.voice_id = voice_ids[DEFAULT_VOICE_GENDER]

    def set_gender(self, gender) -> None:
        """앱에서 고른 목소리(male/female)로 바꿉니다. 값이 없거나 이상하면 기본값."""
        self.gender = gender if gender in self.voice_ids else DEFAULT_VOICE_GENDER
        self.voice_id = self.voice_ids[self.gender]

    def _cache_path(self, text: str, voice_id: str) -> Path:
        digest = hashlib.sha1(f"{voice_id}|{text}".encode("utf-8")).hexdigest()[:16]
        return CACHE_DIR / f"{digest}.wav"

    def prepare(self, text: str, voice_id: Optional[str] = None) -> Path:
        voice_id = voice_id or self.voice_id
        path = self._cache_path(text, voice_id)
        if not path.exists():
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            synthesize_speech(text, self.eleven_key, voice_id)
            convert_mp3_to_wav(self.ffmpeg)
            shutil.copyfile(TTS_WAV, path)
        return path

    def say(self, text: str, cache: bool = True) -> None:
        """cache=False: AI가 그때그때 만든 문장(캐시에 쌓지 않음)."""
        print("누고: " + text)
        if cache:
            path = self.prepare(text)
        else:
            synthesize_speech(text, self.eleven_key, self.voice_id)
            convert_mp3_to_wav(self.ffmpeg)
            path = TTS_WAV
        subprocess.run([self.aplay, "-D", AUDIO_DEVICE, str(path)], check=True)

    def play_file(self, path: Path) -> None:
        subprocess.run([self.aplay, "-q", "-D", AUDIO_DEVICE, str(path)], check=False)


def make_dingdong(path: Path, rate: int = 44100) -> None:
    """기본 '딩동' 효과음(E5 → C5 종소리)을 만들어 저장합니다."""
    def bell(freq: float, start: float, length: float, total: np.ndarray) -> None:
        t = np.arange(int(length * rate)) / rate
        env = np.exp(-t / 0.45) * np.minimum(1.0, t / 0.005)
        tone = (np.sin(2 * np.pi * freq * t) + 0.35 * np.sin(2 * np.pi * freq * 2.0 * t)
                + 0.12 * np.sin(2 * np.pi * freq * 3.0 * t)) * env
        i = int(start * rate)
        total[i:i + len(tone)] += tone[: len(total) - i]

    total = np.zeros(int(2.0 * rate))
    bell(659.25, 0.00, 1.4, total)   # 딩
    bell(523.25, 0.55, 1.45, total)  # 동
    total = total / np.max(np.abs(total)) * 0.6
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((total * 32767).astype(np.int16).tobytes())


def dingdong_path() -> Path:
    if DINGDONG_CUSTOM.exists():
        return DINGDONG_CUSTOM
    path = CACHE_DIR / "dingdong_default.wav"
    if not path.exists():
        make_dingdong(path)
    return path


def load_voice_ids() -> dict:
    """clova.env에서 남/여 Voice ID를 읽습니다. 따로 없으면 기존 ELEVENLABS_VOICE_ID를 씁니다."""
    default = os.getenv("ELEVENLABS_VOICE_ID")
    ids = {
        "male": os.getenv("ELEVENLABS_VOICE_ID_MALE") or default,
        "female": os.getenv("ELEVENLABS_VOICE_ID_FEMALE") or default,
    }
    if not all(ids.values()):
        raise RuntimeError(
            f"ElevenLabs 목소리 설정을 찾지 못했습니다. {ENV_FILE}에 ELEVENLABS_VOICE_ID "
            "(또는 ELEVENLABS_VOICE_ID_MALE / ELEVENLABS_VOICE_ID_FEMALE)를 추가해 주세요."
        )
    return ids


# ───────────────────────── 방문 1건의 상태 ─────────────────────────
@dataclass
class VisitContext:
    voice: Voice
    arecord: str
    settings: dict
    transcript: list = field(default_factory=list)  # [{"speaker": "nugo"/"visitor", "text": ...}]
    result: dict = field(default_factory=lambda: {
        "type": "unclear", "purposeText": "", "summary": "",
        "requiresAction": True, "recipientMatched": False,
    })     # type, purposeText, summary, requiresAction ...
    session: object = field(default_factory=NullSession)
    retry_count: int = 0
    intervention_requested: bool = False
    user_responded: bool = False
    end_reason: str = "completed"   # completed / no_response / recognition_failed / user_ended / user_timeout / error
    photo_storage_path: Optional[str] = None
    schedule: Optional[dict] = None   # 방문자가 확인한 visit_schedules 일정
    schedules: list = field(default_factory=list)  # 오늘 날짜의 일정 후보
    schedule_ready: threading.Event = field(default_factory=threading.Event)  # 일정 조회가 끝나면 set
    first_decision: Optional[dict] = None  # 분류할 때 Gemini가 함께 준 일반 방문 첫 답변
    threat: bool = False  # 위협·욕설·강요가 있었는지(Gemini 판단)
    started: float = field(default_factory=time.monotonic)

    @property
    def home_status(self) -> str:
        return "home" if self.settings.get("homeStatus") == "home" else "away"

    def check_takeover(self) -> None:
        """PWA에서 '직접 응대'가 들어왔으면 AI 응대를 멈추고 빠져나갑니다."""
        self.session.reject_non_takeover()
        if self.session.takeover_pending():
            raise TakeoverRequested()

    def say(self, text: str, cache: bool = True) -> None:
        self.check_takeover()
        self.transcript.append({"speaker": "nugo", "text": text})
        self.voice.say(text, cache=cache)
        self.session.add_message("nugo", text, "tts_fixed" if cache else "tts_ai")

    def hear(self) -> Optional[str]:
        """한 번 녹음하고 인식합니다. 실패하면 None. 녹음 중 직접 응대 요청이 오면 바로 전환."""
        self.check_takeover()
        print("\n말씀해 주세요 (말이 끝나면 바로 인식).")
        status = record_until_silence(self.arecord, INPUT_WAV, self.session.takeover_pending)
        if status == "stopped":
            self.check_takeover()
            return None
        if status != "speech":
            print(f"음성 인식 실패: {'말소리 없음' if status == 'silence' else '녹음 오류'}")
            return None
        try:
            text = clova_stt(INPUT_WAV)
        except (RuntimeError, OSError, requests.RequestException) as exc:
            print(f"음성 인식 실패: {exc}")
            return None
        print(f"\n방문자: {text}")
        self.transcript.append({"speaker": "visitor", "text": text})
        self.session.add_message("visitor", text, "stt")
        return text

    def listen_with_retries(self, accept=None) -> Optional[str]:
        """답을 듣습니다. 인식 실패(또는 accept가 False)면 '네?' → '다시 한번 말씀해 주세요.' 순서로 재질문."""
        for attempt in range(len(REPROMPTS) + 1):
            text = self.hear()
            if text and (accept is None or accept(text)):
                return text
            if attempt < len(REPROMPTS):
                self.retry_count += 1
                self.say(REPROMPTS[attempt])
        return None

    def visitor_text(self) -> str:
        return " / ".join(t["text"] for t in self.transcript if t["speaker"] == "visitor")

    def transcript_text(self) -> str:
        return "\n".join(
            f"{'누고' if t['speaker'] == 'nugo' else '방문자'}: {t['text']}" for t in self.transcript
        )


# ───────────────────────── Gemini ─────────────────────────
_model_skip_until: dict[str, float] = {}   # 모델별로 혼잡·한도 초과 후 잠시 건너뛰는 시각
GEMINI_FALLBACK_MODELS = [m.strip() for m in
                          (os.getenv("GEMINI_FALLBACK_MODELS") or "gemini-3.1-flash-lite,gemini-3.6-flash").split(",")
                          if m.strip()]
_thinking_supported = True # 모델이 '생각 줄이기' 설정을 거부하면 False로 바뀜


def _thinking_config():
    """응답 속도를 위해 Gemini의 생각 단계를 최소로. SDK·모델이 지원하지 않으면 None."""
    if not _thinking_supported:
        return None
    for kwargs in ({"thinking_level": "low"}, {"thinking_budget": 0}):
        try:
            return types.ThinkingConfig(**kwargs)
        except Exception:
            continue
    return None


def ask_gemini_json(gemini, model_name: str, instruction: str, contents: str) -> Optional[dict]:
    """Gemini에게 JSON 형식 답을 받습니다. 첫 모델이 혼잡·한도 초과면 바로 예비 모델로 다시 묻고,
    모두 실패하거나 시간 초과면 None(→ 기본 응대)."""
    global _thinking_supported
    if gemini is None:
        return None
    models = list(dict.fromkeys([model_name, *GEMINI_FALLBACK_MODELS]))
    for model in models:
        wait = _model_skip_until.get(model, 0.0) - time.monotonic()
        if wait > 0:
            print(f"[Gemini] {model} 혼잡·한도 초과로 {wait:.0f}초 더 쉬는 중 → 건너뜀")
            continue
        for _ in range(2):  # 두 번째는 '생각 줄이기' 설정을 끄고 다시 보낼 때만
            config = {"system_instruction": instruction, "response_mime_type": "application/json"}
            thinking = _thinking_config()
            if thinking is not None:
                config["thinking_config"] = thinking
            started = time.monotonic()
            try:
                response = gemini.models.generate_content(
                    model=model, contents=contents, config=types.GenerateContentConfig(**config))
                print(f"[Gemini] {model} 응답 {time.monotonic() - started:.1f}초")
                data = json.loads((getattr(response, "text", None) or "").strip())
                return data if isinstance(data, dict) else None
            except Exception as exc:
                message = str(exc)
                if thinking is not None and "INVALID_ARGUMENT" in message and "thinking" in message.lower():
                    _thinking_supported = False
                    print("[Gemini] 생각 줄이기 설정 미지원 → 끄고 다시 시도")
                    continue
                if "DEADLINE" in message or "504" in message or "timed out" in message.lower():
                    _model_skip_until[model] = time.monotonic() + GEMINI_COOLDOWN_SEC
                    print(f"[Gemini] {model} {time.monotonic() - started:.1f}초 시간 초과 → 기본 응대")
                    return None  # 이미 오래 기다렸으므로 다른 모델은 시도하지 않음
                if "429" in message or "503" in message or "UNAVAILABLE" in message or "RESOURCE_EXHAUSTED" in message:
                    _model_skip_until[model] = time.monotonic() + GEMINI_COOLDOWN_SEC  # 혼잡·한도 초과만 잠시 쉼
                    print(f"[Gemini] {model} {'한도 초과' if '429' in message else '혼잡'} → 예비 모델로 전환")
                else:  # 모델 이름·결제·키 문제 등: 쉬지 않고 원인을 그대로 기록
                    print(f"[Gemini] {model} 오류 → 예비 모델로 전환: {message[:300]}")
                break
    print("[Gemini] 사용할 수 있는 모델이 없어 기본 응대")
    return None


def classify_purpose(gemini, model_name: str, text: str, ctx=None) -> tuple[str, str]:
    """(type, summary)를 돌려줍니다. 키워드로 먼저 판단하고, 애매하면 Gemini에게 묻습니다.
    일반 방문이면 Gemini가 함께 준 첫 답변을 ctx.first_decision에 담아 다시 묻지 않게 합니다."""
    for visit_type, words in KEYWORDS:
        if any(word in text for word in words):
            return visit_type, text
    data = ask_gemini_json(gemini, model_name, CLASSIFY_INSTRUCTION, text)
    if not data:
        return "general", text  # Gemini를 쓸 수 없으면 일반 방문으로 처리
    visit_type = data.get("type")
    if ctx is not None:
        ctx.threat = bool(data.get("threat"))
    if visit_type not in VALID_TYPES and visit_type != "unclear":
        visit_type = "general"
    if visit_type == "general" and ctx is not None and data.get("action") in ("continue", "end", "request_user"):
        ctx.first_decision = data
    return visit_type, str(data.get("summary") or text)


# ───────────────────────── 사용자 개입·알림 (4단계에서 Firebase 연결) ─────────────────────────
def request_user_intervention(ctx: VisitContext, reason: str) -> bool:
    """사용자에게 직접 응대를 요청(푸시)하고 INTERVENTION_TIMEOUT_SEC초 동안 기다립니다.
    그 사이 '직접 응대'가 오면 TakeoverRequested로 빠져나가고, 오지 않으면 False."""
    ctx.intervention_requested = True
    print(f"[개입 요청] {reason} → {INTERVENTION_TIMEOUT_SEC}초 대기")
    ctx.session.request_intervention(reason, INTERVENTION_TIMEOUT_SEC)
    deadline = time.monotonic() + INTERVENTION_TIMEOUT_SEC
    while time.monotonic() < deadline:
        ctx.check_takeover()
        time.sleep(0.2)
    ctx.session.block_takeover()  # 20초가 지나면 늦게 온 직접 응대는 받지 않음
    ctx.end_reason = "no_response"
    print("[개입 요청] 사용자 응답 없음")
    return False


def send_alert(ctx: VisitContext, reason: str) -> None:
    """사용자에게 즉시 알림(푸시)."""
    print(f"[알림] {reason}")
    ctx.session.alert_risk(reason)


# ───────────────────────── 유형별 응대 ─────────────────────────
def handle_leave_item(ctx: VisitContext, gemini, model_name: str) -> None:
    """택배·음식배달: 재실 여부와 상관없이 놓고 가 달라고 안내."""
    ctx.say(MSG_LEAVE_ITEM)
    label = "택배" if ctx.result["type"] == "parcel" else "음식배달"
    ctx.result.update(requiresAction=False, summary=f"{label} 방문 / 문 앞 보관 안내")


def handle_registered_mail(ctx: VisitContext, gemini, model_name: str) -> None:
    if ctx.home_status != "home":
        ctx.say(MSG_MAIL_REVISIT)
        ctx.result.update(requiresAction=False, summary="등기 방문 / 재방문 요청")
        return

    recipient = str(ctx.settings.get("recipientName") or "")
    ctx.say(MSG_ASK_NAME)
    spoken = ctx.listen_with_retries(accept=lambda text: name_matches(text, recipient))
    if spoken is None:
        ctx.say(MSG_MISMATCH)
        ctx.result.update(recipientMatched=False, requiresAction=False,
                          summary="등기 방문 / 수취인 확인 실패")
        return

    ctx.say(MSG_MATCHED)
    ctx.result.update(recipientMatched=True, requiresAction=True)
    if request_user_intervention(ctx, "등기 수령 – 수취인 확인 완료"):
        ctx.user_responded = True
        ctx.result["summary"] = "등기 방문 / 수취인 확인 완료, 사용자 직접 응대"
    else:
        ctx.say(MSG_NO_RESPONSE)
        ctx.result["summary"] = "등기 방문 / 수취인 확인 완료, 사용자 미응답"


def handle_inspection(ctx: VisitContext, gemini, model_name: str) -> None:
    ctx.result["requiresAction"] = True
    if ctx.home_status != "home":
        ctx.say(MSG_INSPECTION_AWAY)
        ctx.result["summary"] = "점검 방문 / 안내문 요청"
        return
    ctx.say(MSG_WAIT)
    if request_user_intervention(ctx, "점검 방문"):
        ctx.user_responded = True
        ctx.result["summary"] = "점검 방문 / 사용자 직접 응대"
    else:
        ctx.say(MSG_INSPECTION_AWAY)
        ctx.result["summary"] = "점검 방문 / 사용자 미응답, 안내문 요청"

def handle_service(ctx: VisitContext, gemini, model_name: str) -> None:
    """설치·수리: 재실이면 사용자에게 직접 응대를 요청하고, 부재면 안내문을 부탁합니다."""
    label = TYPE_LABEL[display_type(ctx.result["type"])]
    ctx.result["requiresAction"] = True
    if ctx.home_status != "home":
        ctx.say(MSG_SERVICE_AWAY)
        ctx.result["summary"] = f"{label} 방문 / 안내문 요청"
        return
    ctx.say(MSG_WAIT)
    if request_user_intervention(ctx, f"{label} 방문"):
        ctx.user_responded = True
        ctx.result["summary"] = f"{label} 방문 / 사용자 직접 응대"
    else:
        ctx.say(MSG_SERVICE_AWAY)
        ctx.result["summary"] = f"{label} 방문 / 사용자 미응답, 안내문 요청"

def handle_general(ctx: VisitContext, gemini, model_name: str) -> None:
    ctx.result["requiresAction"] = True
    for turn in range(GENERAL_MAX_TURNS):
        if turn == 0 and ctx.first_decision:
            decision, ctx.first_decision = ctx.first_decision, None
        else:
            decision = ask_gemini_json(gemini, model_name, GENERAL_INSTRUCTION, ctx.transcript_text())
        if not decision:
            # AI가 판단할 수 없으면: 재실이면 사용자에게 넘기고, 부재면 용건 전달 안내
            if ctx.home_status == "home":
                ctx.say(MSG_WAIT)
                if request_user_intervention(ctx, f"일반 방문 – {ctx.result.get('purposeText', '')}"):
                    ctx.user_responded = True
                    return
            ctx.say(MSG_GENERAL_AWAY)
            return
        action = decision.get("action")
        reply = str(decision.get("reply") or "").strip()
        if decision.get("summary"):
            ctx.result["summary"] = f"일반 방문 / {decision['summary']}"
        print(f"[AI 판단] action={action}")

        if action == "request_user":
            if ctx.home_status == "home":
                # AI가 상황에 맞춰 만든 말(예: "이사 견적 상담이시군요. 잠시만요.")이 있으면 그걸로 응대
                ctx.say(reply, cache=False) if reply else ctx.say(MSG_WAIT)
                if request_user_intervention(ctx, f"일반 방문 – {ctx.result.get('summary', '')}"):
                    ctx.user_responded = True
                    return
            ctx.say(MSG_GENERAL_AWAY)
            return

        if action == "continue" and turn < GENERAL_MAX_TURNS - 1 and reply:
            ctx.say(reply, cache=False)
            if ctx.listen_with_retries() is None:
                ctx.end_reason = "recognition_failed"
                ctx.say(MSG_FAIL)
                return
            continue

        # end 이거나 최대 턴에 도달
        if reply and action == "end":
            ctx.say(reply, cache=False)
        else:
            ctx.say(MSG_GENERAL_AWAY)
        return


def handle_risk(ctx: VisitContext, gemini, model_name: str) -> None:
    """위협·욕설·강요가 있으면 바로 알림 + 거절.
    단순히 신원·용건을 밝히지 않은 경우는 한 번 더 묻고, 답에 따라 알맞은 응대로 넘어갑니다."""
    if not ctx.threat:
        ctx.say(MSG_RISK_PROBE)
        if ctx.listen_with_retries() is not None:
            new_type, summary = classify_purpose(gemini, model_name, ctx.visitor_text(), ctx)
            print(f"재판단: {new_type} ({summary})")
            if new_type in HANDLERS and new_type != "risk_unknown":
                ctx.result.update(type=new_type, purposeText=ctx.visitor_text(), summary=summary)
                ctx.session.set_visit_type(display_type(new_type), CATEGORY[display_type(new_type)])
                HANDLERS[new_type](ctx, gemini, model_name)
                return
    send_alert(ctx, "위험·미확인 방문")
    ctx.say(MSG_RISK)
    ctx.result.update(requiresAction=True, summary=f"위험·미확인 방문 / {ctx.result.get('purposeText', '')}")


HANDLERS = {
    "registered_mail": handle_registered_mail,
    "parcel": handle_leave_item,
    "food_delivery": handle_leave_item,
    "inspection": handle_inspection,
    "installation": handle_service,
    "repair": handle_service,
    "general": handle_general,
    "risk_unknown": handle_risk,
}


SCHEDULE_IGNORE_WORDS = {"방문", "예약", "일정", "신청"}
SCHEDULE_NO_WORDS = ("아니", "아뇨", "아닌", "아녜요", "모르")
SCHEDULE_YES_WORDS = ("네", "예", "맞", "그렇", "응", "어어")
SCHEDULE_TIME_RANGE_MAX_H = 4   # 일정 시간 폭이 이보다 길면 시각을 말하지 않고 '오늘'만


def schedule_title_words(schedule: dict) -> list:
    title = str(schedule.get("title") or "")
    return [w for w in re.split(r"\s+", title) if len(w) >= 2 and w not in SCHEDULE_IGNORE_WORDS]


def schedule_when(schedule: dict) -> str:
    """일정 시작 시각을 '오늘 오후 2시쯤' 형태로. 시간 폭이 너무 넓으면 '오늘'."""
    start, end = schedule.get("startAt"), schedule.get("endAt")
    try:
        if end - start > timedelta(hours=SCHEDULE_TIME_RANGE_MAX_H):
            return "오늘"
        t = start.astimezone(KST)
    except Exception:
        return "오늘"
    ampm = "오전" if t.hour < 12 else "오후"
    hour = t.hour % 12 or 12
    return f"오늘 {ampm} {hour}시" + (f" {t.minute}분" if t.minute else "") + "쯤"


def schedule_confirmed(answer: str, schedule: dict) -> bool:
    """방문자 답이 '맞다'인지. 부정어가 있으면 False, 긍정어나 일정 제목 단어가 있으면 True."""
    a = answer.replace(" ", "")
    if any(w in a for w in SCHEDULE_NO_WORDS):
        return False
    return any(w in a for w in SCHEDULE_YES_WORDS) or any(w in answer for w in schedule_title_words(schedule))


def match_schedule(ctx: VisitContext, visit_type: str) -> Optional[dict]:
    """오늘 일정 중 방문자가 말한 용건과 맞는 일정을 돌려줍니다(지금 시각과 가까운 일정부터).
    일정 제목의 단어(예: '에어컨')가 방문자 말에 있으면 우선, 없으면 일정 type이 방문 유형과 같은 것."""
    if visit_type in ("risk_unknown", "unclear"):
        return None
    ctx.schedule_ready.wait(1.0)  # 일정 조회는 초인종 때 시작해서 보통 이미 끝나 있음
    text = ctx.visitor_text()
    for schedule in ctx.schedules:
        if any(w in text for w in schedule_title_words(schedule)):
            return schedule
    for schedule in ctx.schedules:
        if schedule.get("type") in (visit_type, display_type(visit_type)):
            return schedule
    return None


def handle_visit(ctx: VisitContext, gemini, model_name: str) -> None:
    """누구세요? → 목적 파악(최대 2번 재질문) → 유형별 응대."""
    ctx.voice.play_file(dingdong_path())  # 딩동 → 누구세요?
    ctx.say(MSG_WHO)
    visit_type = None
    for attempt in range(len(REPROMPTS) + 1):
        if ctx.hear():
            visit_type, summary = classify_purpose(gemini, model_name, ctx.visitor_text(), ctx)
            print(f"판단: {visit_type} ({summary})")
            if visit_type != "unclear":
                break
        if attempt < len(REPROMPTS):
            ctx.retry_count += 1
            ctx.say(REPROMPTS[attempt])
    else:
        visit_type = None

    if visit_type is None or visit_type == "unclear":
        ctx.end_reason = "recognition_failed"
        ctx.say(MSG_FAIL)
        ctx.result.update(type="unclear", purposeText=ctx.visitor_text(),
                          requiresAction=True, summary="방문 / 목적 확인 실패")
        return

    schedule = match_schedule(ctx, visit_type)
    if schedule:
        title = str(schedule.get("title") or "").strip() or "방문"
        print(f"[일정] 방문 목적이 일정과 비슷함: {title} → 방문자에게 확인")
        ctx.say(f"혹시 {schedule_when(schedule)} 예약한 {title} 맞으세요?")
        answer = ctx.listen_with_retries()
        if answer and schedule_confirmed(answer, schedule):
            print("[일정] 방문자가 예약 일정 확인")
            # 일반 방문으로 분류됐어도 일정 유형(설치·점검·수리 등)이 있으면 그 유형으로 응대
            if visit_type == "general" and schedule.get("type") in HANDLERS:
                visit_type = schedule["type"]
            ctx.result["scheduleMatched"] = True
            ctx.schedule = schedule
            ctx.session.update(scheduleId=schedule["id"], scheduleTitle=schedule.get("title"),
                               scheduleType=schedule.get("type"))
        else:
            print("[일정] 예약 일정과 다름 → 일반 응대")
            schedule = None

    ctx.result.update(type=visit_type, purposeText=ctx.visitor_text(), summary=summary)
    ctx.session.set_visit_type(display_type(visit_type), CATEGORY[display_type(visit_type)])
    HANDLERS[visit_type](ctx, gemini, model_name)
    if schedule:
        ctx.result["summary"] = f"{ctx.result.get('summary', '')} (예약 일정)"


# ───────────────────────── 직접 응대 ─────────────────────────
def run_user_mode(ctx: VisitContext) -> None:
    """AI 답변 생성을 멈추고, 방문자 STT는 계속하면서 PWA가 보낸 문장을 재생합니다."""
    session = ctx.session
    session.start_user_mode()
    ctx.user_responded = True
    ctx.result.setdefault("type", "unclear")
    ctx.result.setdefault("purposeText", ctx.visitor_text())
    summary = str(ctx.result.get("summary") or "")
    label = TYPE_LABEL.get(display_type(ctx.result["type"]))
    base = summary if " / " in summary else (f"{label} 방문" if label else "방문")
    ctx.result["summary"] = f"{base} / 사용자 직접 응대"
    print("[직접 응대] 시작 – AI 답변 생성을 멈춥니다.")
    last_activity = time.monotonic()
    stt_pool = ThreadPoolExecutor(max_workers=1)  # 받아쓰기는 뒤에서 처리 → PWA 요청을 기다리게 하지 않음

    def transcribe(path: Path) -> None:
        try:
            text = clova_stt(path)
        except (RuntimeError, OSError, requests.RequestException):
            return  # 말이 아니었거나 인식 실패
        print(f"\n방문자: {text}")
        ctx.transcript.append({"speaker": "visitor", "text": text})
        session.add_message("visitor", text, "stt")

    try:
        _user_mode_loop(ctx, session, stt_pool, transcribe, last_activity)
    finally:
        stt_pool.shutdown(wait=True, cancel_futures=True)


def _user_mode_loop(ctx, session, stt_pool, transcribe, last_activity) -> None:
    chunk_no = 0
    while True:
        end_cid = session.take_end()
        if end_cid:
            session.reject_pending_say()           # 아직 안 나간 문구는 취소
            session.finish_command(end_cid, "done")
            ctx.end_reason = "user_ended"
            return
        command = session.pop_command()
        if command:
            cid, data = command
            kind = data.get("type")
            custom = data.get("textSource") == "custom"
            last_activity = time.monotonic()
            if kind == "takeover":
                session.finish_command(cid, "done")
            elif kind == "end":
                session.finish_command(cid, "done")
                ctx.end_reason = "user_ended"
                return
            elif kind == "say" and str(data.get("text") or "").strip():
                text = str(data["text"]).strip()
                try:
                    ctx.voice.say(text, cache=not custom)  # 빠른 문구는 캐시해서 다음부터 바로 재생
                except requests.RequestException as exc:
                    session.finish_command(cid, "failed", "tts_failed", str(exc)[:200], delete_text=custom)
                except (subprocess.CalledProcessError, OSError) as exc:
                    session.finish_command(cid, "failed", "playback_failed", str(exc)[:200], delete_text=custom)
                except RuntimeError as exc:
                    session.finish_command(cid, "failed", "tts_failed", str(exc)[:200], delete_text=custom)
                else:
                    session.add_message("user", text, "user_custom" if custom else "user_preset", command_id=cid)
                    if not custom:  # 직접 입력 문장은 방문 기록에 남기지 않음
                        ctx.transcript.append({"speaker": "user", "text": text})
                    session.finish_command(cid, "done", delete_text=custom)
                    if data.get("endAfter"):
                        ctx.end_reason = "user_ended"
                        return
            else:
                session.finish_command(cid, "failed", "invalid_command", "type이 없거나 say에 text가 없음",
                                       delete_text=custom)
            continue

        if time.monotonic() - last_activity >= USER_IDLE_TIMEOUT_SEC:
            print(f"[직접 응대] {USER_IDLE_TIMEOUT_SEC}초 동안 요청이 없어 종료합니다.")
            ctx.end_reason = "user_timeout"
            return

        # 방문자 말 녹음 (PWA 요청이 오면 바로 끊고 요청부터 처리). 받아쓰기는 뒤에서.
        chunk_no += 1
        path = ASSISTANT_DIR / f"live_stt_{chunk_no % 4}.wav"
        if record_until_silence(ctx.arecord, path, session.has_pending) == "speech":
            stt_pool.submit(transcribe, path)


def run_visit(ctx: VisitContext, gemini, model_name: str) -> None:
    """AI 응대 → (직접 응대 요청이 오면) 직접 응대."""
    try:
        handle_visit(ctx, gemini, model_name)
    except TakeoverRequested:
        run_user_mode(ctx)


# ───────────────────────── 기타 도우미 ─────────────────────────
def record_until_silence(arecord: str, path: Path, should_stop=lambda: False) -> str:
    """말이 시작되면 녹음하고, 말이 끝나면(VAD_END_SILENCE_SEC 침묵) 바로 멈춥니다.
    결과: 'speech'(path에 저장) / 'silence'(말 없음) / 'stopped'(should_stop) / 'error'."""
    mic = os.getenv("NUGO_MIC_DEVICE") or AUDIO_DEVICE
    rate = 16000
    frame_bytes = rate * VAD_FRAME_MS // 1000 * 2
    proc = subprocess.Popen(
        [arecord, "-q", "-D", mic, "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw"],
        stdout=subprocess.PIPE,
    )
    pre_roll = collections.deque(maxlen=10)   # 말 시작 직전 0.3초도 함께 담음
    frames: list[bytes] = []
    calibration: list[float] = []
    noise = None
    voiced_run = 0
    speaking = False
    silence = 0.0
    started = time.monotonic()
    result = "silence"
    try:
        while True:
            if should_stop():
                result = "stopped"
                break
            chunk = proc.stdout.read(frame_bytes)
            if len(chunk) < frame_bytes:
                result = "speech" if speaking else "error"
                break
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
            rms = float(np.sqrt(np.mean(samples * samples)))
            if noise is None:  # 처음 0.24초로 주변 소음 측정
                calibration.append(rms)
                pre_roll.append(chunk)
                if len(calibration) >= 8:
                    noise = min(float(np.median(calibration)), 1500.0)
                continue
            threshold = max(VAD_MIN_RMS, noise * VAD_NOISE_MULT)
            if not speaking:
                pre_roll.append(chunk)
                voiced_run = voiced_run + 1 if rms > threshold else 0
                if voiced_run >= 3:  # 0.09초 연속으로 크면 말 시작
                    speaking = True
                    frames.extend(pre_roll)
                elif rms <= threshold:
                    noise = 0.95 * noise + 0.05 * rms  # 주변 소음 변화를 따라감
                if not speaking and time.monotonic() - started > VAD_START_TIMEOUT_SEC:
                    break
            else:
                frames.append(chunk)
                silence = silence + VAD_FRAME_MS / 1000 if rms <= threshold else 0.0
                if silence >= VAD_END_SILENCE_SEC or time.monotonic() - started > VAD_MAX_SEC:
                    result = "speech"
                    break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
    if result == "speech":
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(b"".join(frames))
        print(f"[녹음] {len(frames) * VAD_FRAME_MS / 1000:.1f}초 (소음 {noise:.0f}, 기준 {max(VAD_MIN_RMS, noise * VAD_NOISE_MULT):.0f})")
    return result


_stt_http = requests.Session()  # 연결을 재사용해서 매번 새로 연결하는 시간을 줄임


def clova_stt(path: Path) -> str:
    """CLOVA STT. 인식된 문장이 없으면 RuntimeError."""
    client_id, client_secret = os.getenv("CLOVA_CLIENT_ID"), os.getenv("CLOVA_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("CLOVA 키가 없습니다.")
    started = time.monotonic()
    with open(path, "rb") as audio:
        response = _stt_http.post(
            STT_URL, data=audio, timeout=15,
            headers={"x-ncp-apigw-api-key-id": client_id, "x-ncp-apigw-api-key": client_secret,
                     "Content-Type": "application/octet-stream"},
        )
    if response.status_code != 200:
        raise RuntimeError(f"CLOVA 오류 HTTP {response.status_code}: {response.text[:200]}")
    text = str((response.json() or {}).get("text") or "").strip()
    print(f"[STT] {time.monotonic() - started:.1f}초")
    if not text:
        raise RuntimeError("인식된 문장이 없습니다.")
    return text


def record_interruptible(arecord: str, should_stop) -> bool:
    """RECORD_SECONDS초 녹음. should_stop()이 True가 되면 바로 끊고 False를 돌려줍니다."""
    mic = os.getenv("NUGO_MIC_DEVICE") or AUDIO_DEVICE  # setup_audio.sh 적용 시 공유 마이크(nugo_mic)
    proc = subprocess.Popen(
        [arecord, "-q", "-D", mic, "-f", "S16_LE", "-r", "16000",
         "-c", "1", "-d", str(RECORD_SECONDS), str(INPUT_WAV)],
    )
    while proc.poll() is None:
        if should_stop():
            proc.terminate()
            proc.wait()
            return False
        time.sleep(0.1)
    return proc.returncode == 0


def _normalize(text: str) -> str:
    return re.sub(r"[\s.,!?~]", "", text)


def name_matches(spoken: str, recipient: str) -> bool:
    spoken_n, name_n = _normalize(spoken), _normalize(recipient)
    if not name_n:
        return False
    if name_n in spoken_n:
        return True
    # 성을 빼고 이름만 말한 경우 (세 글자 이상 이름)
    return len(name_n) >= 3 and name_n[1:] in spoken_n


def start_phrase_refresher(store, voice, voice_ids: dict) -> None:
    """앱(settings/current.quickPhrases)에서 사용자가 추가한 문구를 주기적으로 확인해
    재시작 없이 미리 음성을 만들어 둡니다. → 직접 응대에서 누르는 즉시 재생."""
    def loop() -> None:
        done: set = set()
        while True:
            try:
                custom = [str(p).strip() for p in (store.get_settings().get("quickPhrases") or []) if str(p).strip()]
                for text in custom:
                    for voice_id in set(voice_ids.values()):
                        if (text, voice_id) in done:
                            continue
                        voice.prepare(text, voice_id)
                        done.add((text, voice_id))
            except Exception as exc:
                print(f"[빠른 문구 준비] 실패: {exc}")
            time.sleep(PHRASE_REFRESH_SEC)
    threading.Thread(target=loop, daemon=True).start()


def load_settings(store) -> dict:
    """settings/current를 읽습니다. 실패하면 빈 설정(→ 부재로 간주, 기본 목소리)."""
    try:
        return store.get_settings()
    except Exception as exc:
        print(f"[설정] 읽기 실패 → 기본값 사용(부재로 간주): {exc}")
        return {}


def capture_visit_photo() -> Optional[Path]:
    """delivery_monitor가 저장한 최신 장면을 방문 사진으로 복사합니다."""
    try:
        if time.time() - LATEST_FRAME.stat().st_mtime > 5:
            print("[사진] 최신 장면이 오래됐습니다. delivery_monitor 실행 여부를 확인하세요.")
            return None
    except FileNotFoundError:
        print("[사진] 최신 장면이 없습니다. delivery_monitor 실행 여부를 확인하세요.")
        return None
    VISIT_PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    path = VISIT_PHOTO_DIR / f"visit_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.jpg"
    shutil.copyfile(LATEST_FRAME, path)
    print(f"[사진] 방문 사진 저장: {path.name}")
    return path


def start_photo_upload(store, ctx: VisitContext, photo: Optional[Path]):
    """방문 사진을 백그라운드로 올리고 세션 문서에 경로를 적습니다(첫 안내 음성을 늦추지 않도록)."""
    if not photo:
        return None

    def upload():
        try:
            ctx.photo_storage_path = store.upload_photo(photo, f"visits/{photo.name}")
            ctx.session.set_photo(ctx.photo_storage_path)
            print(f"[사진] 업로드 완료: {ctx.photo_storage_path}")
        except Exception as exc:
            print(f"[사진] 업로드 실패(로컬 사진은 유지): {exc}")

    thread = threading.Thread(target=upload, daemon=True)
    thread.start()
    return thread


def start_schedule_lookup(store, ctx: VisitContext):
    """오늘 날짜의 방문 일정을 백그라운드로 찾아 둡니다.
    방문 목적이 일정과 비슷하면 handle_visit에서 '예약한 ○○ 맞으세요?'로 확인하고,
    방문자가 맞다고 하면 그때 세션과 방문 기록에 일정을 붙입니다."""
    def lookup():
        try:
            ctx.schedules = find_today_schedules(store)
            names = ", ".join(f"{s.get('title')}({s.get('type')})" for s in ctx.schedules)
            print(f"[일정] 오늘 일정 {len(ctx.schedules)}개" + (f": {names}" if names else ""))
        finally:
            ctx.schedule_ready.set()

    thread = threading.Thread(target=lookup, daemon=True)
    thread.start()
    return thread


def save_visit(store, ctx: VisitContext, photo: Optional[Path]) -> Optional[str]:
    r = ctx.result
    visit_type = r.get("type", "unclear")
    display = display_type(visit_type)
    visit = {
        "type": display,
        "typeLabel": TYPE_LABEL[display],
        "internalType": visit_type,
        "riskAlert": visit_type == "risk_unknown",
        "purposeText": r.get("purposeText", ""),
        "recipientMatched": r.get("recipientMatched", False),
        "requiresAction": r.get("requiresAction", True),
        "summary": r.get("summary", ""),
        "scheduleMatched": r.get("scheduleMatched", False),
        # v2 추가 필드
        "category": CATEGORY[display],
        "homeStatus": ctx.home_status,
        "voiceGender": ctx.voice.gender,
        "transcript": ctx.transcript,
        "retryCount": ctx.retry_count,
        "interventionRequested": ctx.intervention_requested,
        "userResponded": ctx.user_responded,
        "handledBy": "user" if ctx.user_responded else "ai",
        "durationSec": round(time.monotonic() - ctx.started, 1),
        "visitStartedAt": datetime.now(timezone.utc) - timedelta(seconds=time.monotonic() - ctx.started),
        "sessionId": ctx.session.session_id,
        "scheduleId": ctx.schedule["id"] if ctx.schedule else None,
        "scheduleTitle": ctx.schedule.get("title") if ctx.schedule else None,
        "scheduleType": ctx.schedule.get("type") if ctx.schedule else None,
    }
    if photo:
        visit["photoLocalPath"] = str(photo)
        visit["photoStoragePath"] = ctx.photo_storage_path  # 업로드 실패 시 None
    visit_id = store.save_visit(visit)
    print(f"방문기록 저장 완료 ({visit_id}): {visit['summary']}")
    return visit_id


# ───────────────────────── 메인 ─────────────────────────
def make_doorbell_buttons(press_event):
    """HAT 버튼(GPIO17)과, 설정 시 외부 초인종 버튼을 함께 감시한다.

    외부 초인종(SN-CH00_TX)은 차임벨(SN-CH03)과 연결된 상태 그대로 두고,
    버튼 선 중 '평소 약 3V' 쪽을 GPIO에, '0V' 쪽을 GND에 연결한다.
    평소 HIGH, 누르면 LOW. 차임벨 회로에 전류를 흘리지 않도록 내부 풀업/풀다운은 쓰지 않는다.
    clova.env: NUGO_EXT_BUTTON=1 (사용), NUGO_EXT_BUTTON_PIN=12 (기본값)
    """
    def fire(source):
        def _handler():
            press_event.source = source
            press_event.set()
        return _handler

    press_event.source = ""
    hat = Button(17, pull_up=True, bounce_time=0.1)
    hat.when_released = fire("HAT 버튼")
    buttons = [hat]
    if os.getenv("NUGO_EXT_BUTTON", "0") == "1":
        pin = int(os.getenv("NUGO_EXT_BUTTON_PIN", "12"))
        ext = Button(pin, pull_up=None, active_state=False, bounce_time=0.15)
        ext.when_released = fire("외부 초인종")
        buttons.append(ext)
        print(f"[NUGO] 외부 초인종 사용: GPIO{pin}")
    return buttons


def main() -> None:
    arecord = require_program("arecord")
    ffmpeg = require_program("ffmpeg")
    aplay = require_program("aplay")
    load_dotenv(ENV_FILE)

    eleven_key = os.getenv("ELEVENLABS_API_KEY")
    if not eleven_key:
        raise RuntimeError(f"ElevenLabs 설정을 찾지 못했습니다. {ENV_FILE}에 ELEVENLABS_API_KEY를 추가해 주세요.")

    voice_ids = load_voice_ids()
    voice = Voice(eleven_key, voice_ids, ffmpeg, aplay)
    store = get_store()
    init_live(store)

    gemini_key = os.getenv("GEMINI_API_KEY")
    model_name = os.getenv("GEMINI_MODEL") or MODEL_NAME
    gemini = None
    if gemini_key:
        gemini = genai.Client(
            api_key=gemini_key,
            http_options=types.HttpOptions(timeout=GEMINI_VISIT_TIMEOUT_MS),
        )
    print(f"Gemini 모델: {model_name}" if gemini else "Gemini 키가 없어 키워드로만 판단합니다.")

    print("안내 음성을 준비하는 중... (처음 한 번만 오래 걸립니다)")
    phrases = list(FIXED_MESSAGES) + list(QUICK_PHRASES)
    try:  # PWA가 settings/current.quickPhrases에 빠른 문구 목록을 저장해 두었으면 그것도 준비
        phrases += [str(p).strip() for p in (store.get_settings().get("quickPhrases") or []) if str(p).strip()]
    except Exception:
        pass
    for voice_id in set(voice_ids.values()):
        for text in dict.fromkeys(phrases):
            try:
                voice.prepare(text, voice_id)
            except Exception as exc:
                print(f"[음성 준비 실패] {text}: {exc}")

    dingdong_path()  # 효과음 파일 미리 준비
    start_phrase_refresher(store, voice, voice_ids)
    press_event = threading.Event()
    buttons = make_doorbell_buttons(press_event)
    print("\n[NUGO] 초인종 버튼을 기다리는 중입니다. 종료하려면 Ctrl+C를 누르세요.")

    try:
        while True:
            try:
                press_event.clear()  # 응대 중에 눌린 것은 무시
                while not press_event.wait(1.0):
                    pass
                print(f"\n[NUGO] 초인종이 눌렸습니다. ({press_event.source})")

                VISIT_FLAG.touch()  # 대화 시작 표시 → delivery_monitor가 이벤트를 끝내지 않음
                photo = capture_visit_photo()
                settings = load_settings(store)
                voice.set_gender(settings.get("voiceGender"))
                print(f"[설정] 재실: {settings.get('homeStatus')} / 목소리: {voice.gender}")

                home_status = "home" if settings.get("homeStatus") == "home" else "away"
                session = open_session(store, home_status, voice.gender)
                ctx = VisitContext(voice=voice, arecord=arecord, settings=settings, session=session)
                upload_thread = start_photo_upload(store, ctx, photo)
                schedule_thread = start_schedule_lookup(store, ctx)
                visit_id = None
                try:
                    run_visit(ctx, gemini, model_name)
                except Exception:
                    ctx.end_reason = "error"
                    raise
                finally:
                    # 도중에 오류가 나도 지금까지의 기록은 저장하고 세션을 닫음
                    if upload_thread:
                        upload_thread.join(timeout=15)
                    schedule_thread.join(timeout=5)
                    try:
                        visit_id = save_visit(store, ctx, photo)
                    finally:
                        session.end(ctx.end_reason, visit_id)

            except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                print(f"\n오류: {exc}")
            except Exception as exc:  # Firestore 통신 오류 등 위에서 못 잡는 오류
                print(f"\n예상하지 못한 오류: {type(exc).__name__}: {exc}")
                print("[NUGO] 다시 초인종 버튼을 기다립니다.")
            finally:
                VISIT_FLAG.unlink(missing_ok=True)  # 대화가 끝나면(오류가 나도) 표시 파일 삭제

    except KeyboardInterrupt:
        print("\n종료합니다.")
    finally:
        for b in buttons:
            b.close()
        if gemini:
            gemini.close()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError) as exc:
        print(f"\n오류: {exc}")
        raise SystemExit(1)