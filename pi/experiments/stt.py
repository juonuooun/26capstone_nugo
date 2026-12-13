
import json
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

# API 키는 프로젝트 폴더 밖에 보관
env_path = Path.home() / ".config" / "assistant" / "clova.env"
load_dotenv(env_path)

client_id = os.getenv("CLOVA_CLIENT_ID")
client_secret = os.getenv("CLOVA_CLIENT_SECRET")

if not client_id or not client_secret:
    raise RuntimeError(
        f"API 인증 정보를 확인해 주세요: {env_path}"
    )

audio_path = Path.home() / "assistant" / "test.wav"

if not audio_path.exists():
    raise FileNotFoundError(f"녹음 파일이 없습니다: {audio_path}")

url = "https://naveropenapi.apigw.ntruss.com/recog/v1/stt?lang=Kor"

headers = {
    "X-NCP-APIGW-API-KEY-ID": client_id,
    "X-NCP-APIGW-API-KEY": client_secret,
    "Content-Type": "application/octet-stream",
}

print("CLOVA STT 요청 중...")

with audio_path.open("rb") as audio:
    response = requests.post(
        url,
        headers=headers,
        data=audio,
        timeout=60,
    )

if response.status_code == 200:
    result = response.json()
    print("\n인식 결과:")
    print(result.get("text", json.dumps(result, ensure_ascii=False)))
else:
    print("STT 요청 실패:", response.status_code)
    print(response.text)
    response.raise_for_status()