import os
import subprocess
from pathlib import Path
from shutil import which

import requests
from dotenv import load_dotenv

CONFIG_DIR = Path.home() / ".config" / "assistant"
ENV_FILE = CONFIG_DIR / "clova.env"
AUDIO_FILE = Path.home() / "assistant" / "elevenlabs_test.mp3"

load_dotenv(ENV_FILE)

API_KEY = os.getenv("ELEVENLABS_API_KEY")
VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID")
MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2")

TEST_TEXT = "안녕하세요. 저는 누고예요. 일레븐랩스 한국어 음성 출력 테스트입니다."

def main():
    if not API_KEY:
        raise RuntimeError(
            f"ELEVENLABS_API_KEY가 없습니다. {ENV_FILE} 파일에 추가해 주세요."
        )
    if not VOICE_ID:
        raise RuntimeError(
            f"ELEVENLABS_VOICE_ID가 없습니다. {ENV_FILE} 파일에 추가해 주세요. "
            "ElevenLabs에서 한국어를 지원하는 음성을 선택한 뒤 Voice ID를 입력하세요."
        )

    AUDIO_FILE.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE_ID}"
    headers = {
        "xi-api-key": API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    params = {"output_format": "mp3_22050_32"}
    payload = {"text": TEST_TEXT, "model_id": MODEL_ID}

    print("ElevenLabs에 한국어 음성을 요청하는 중...")
    response = requests.post(
        url, headers=headers, params=params, json=payload, timeout=90
    )
    if not response.ok:
        raise RuntimeError(
            f"ElevenLabs API 오류: HTTP {response.status_code}\n"
            f"{response.text[:1000]}"
        )

    AUDIO_FILE.write_bytes(response.content)
    print(f"음성 파일 저장 완료: {AUDIO_FILE}")

    if not which("mpg123"):
        raise RuntimeError(
            "mpg123가 설치되어 있지 않습니다. 라즈베리파이에서 실행하세요:\n"
            "sudo apt install -y mpg123"
        )

    print("reSpeaker 출력 장치(card 2)로 재생합니다...")
    subprocess.run(
        ["mpg123", "-a", "plughw:2,0", str(AUDIO_FILE)],
        check=True,
    )
    print("ElevenLabs TTS 테스트 성공!")

if __name__ == "__main__":
    main()
