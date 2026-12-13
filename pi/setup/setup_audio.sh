#!/usr/bin/env bash
# NUGO 라이브 소리 설정 (Pi에서 한 번만 실행): bash setup_audio.sh
#
# 1) 마이크 공유: STT 녹음과 라이브 소리 전송이 같은 마이크를 동시에 쓰도록 ALSA 'nugo_mic' 장치를 만듭니다.
# 2) MediaMTX: 영상(/cam)과 마이크 소리(/cam_audio)를 따로 내보냅니다(합치면 몇 초 지연되어 분리).
# 3) clova.env에 NUGO_MIC_DEVICE=nugo_mic 를 추가해 nugo_visitor.py가 공유 마이크로 녹음하게 합니다.
#
# 되돌리기: sudo rm /etc/asound.conf
#          cp ~/mediamtx/mediamtx.yml.before_audio ~/mediamtx/mediamtx.yml
#          clova.env에서 NUGO_MIC_DEVICE 줄 삭제
set -euo pipefail

ENV_FILE="$HOME/.config/assistant/clova.env"
MTX_YML="$HOME/mediamtx/mediamtx.yml"

# ReSpeaker 카드를 번호 대신 이름으로 지정 (보드가 바뀌어 번호가 달라져도 그대로 동작)
CARD_NAME=$(arecord -l | awk 'tolower($0) ~ /seeed|wm8960|respeaker/ {print $3; exit}')
CARD_NAME=${CARD_NAME:-seeed2micvoicec}
CARD="CARD=$CARD_NAME,DEV=0"
echo "[1/3] 마이크 공유 장치 만들기 ($CARD_NAME)"

sudo tee /etc/asound.conf >/dev/null <<EOF
# NUGO: 여러 프로그램이 ReSpeaker 마이크를 함께 쓰기 위한 설정
pcm.nugo_mic_shared {
    type dsnoop
    ipc_key 52413
    ipc_perm 0666
    slave {
        pcm "hw:$CARD"
        channels 2
        rate 48000
        format S16_LE
        period_size 1024
        buffer_size 8192
    }
}
pcm.nugo_mic {
    type plug
    slave.pcm "nugo_mic_shared"
}
EOF

if arecord -q -D nugo_mic -f S16_LE -r 16000 -c 1 -d 1 /tmp/nugo_mic_check.wav 2>/tmp/nugo_mic_err.txt; then
    echo "      공유 마이크 녹음 확인 OK"
else
    echo "      ⚠️ 공유 마이크 녹음 실패: $(head -1 /tmp/nugo_mic_err.txt)"
    echo "      이 줄을 그대로 알려 주세요. (설정은 계속 진행합니다)"
fi

echo "[2/3] MediaMTX 설정 (영상과 소리를 따로: /cam 영상, /cam_audio 소리)"
[ -f "$MTX_YML.before_audio" ] || cp "$MTX_YML" "$MTX_YML.before_audio"
sed -i '/^paths:/,$d' "$MTX_YML"
cat >> "$MTX_YML" <<'EOF'
paths:
  # delivery_monitor.py가 보내는 카메라 영상
  cam_video:
    source: publisher
  # 라이브 영상 (기존 주소 유지): cam_video를 그대로 중계
  cam:
    source: rtsp://127.0.0.1:8554/cam_video
  # 라이브 소리: 마이크 → Opus (저지연)
  cam_audio:
    runOnInit: >-
      ffmpeg -loglevel warning
      -fflags nobuffer -thread_queue_size 64 -f alsa -ac 1 -ar 48000 -i nugo_mic
      -c:a libopus -b:a 32k -application lowdelay -frame_duration 20
      -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH
    runOnInitRestart: yes
EOF

echo "[3/3] STT 녹음 장치를 공유 마이크로 변경"
if grep -q '^NUGO_MIC_DEVICE=' "$ENV_FILE"; then
    sed -i 's/^NUGO_MIC_DEVICE=.*/NUGO_MIC_DEVICE=nugo_mic/' "$ENV_FILE"
else
    echo 'NUGO_MIC_DEVICE=nugo_mic' >> "$ENV_FILE"
fi

# 스피커 재생 테스트 (짧은 무음)
if aplay -q -D "plughw:$CARD" /usr/share/sounds/alsa/Front_Center.wav 2>/dev/null; then
    echo "      스피커 재생 확인 OK"
else
    echo "      (스피커 테스트 파일이 없거나 재생 실패 - 초인종 테스트로 확인하세요)"
fi

echo
echo "완료. 다시 시작: sudo systemctl restart nugo-mediamtx nugo-monitor nugo-visitor"
echo "라이브: 영상 /cam, 소리 /cam_audio"