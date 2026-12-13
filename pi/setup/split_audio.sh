#!/usr/bin/env bash
# NUGO 라이브: 영상과 소리를 따로 보내 지연 없애기 (Pi에서 실행): bash split_audio.sh
#   /cam        영상만 (delivery_monitor가 보내는 /cam_video를 그대로 중계, 기존 PWA 주소 유지)
#   /cam_audio  소리만 (공유 마이크 nugo_mic → Opus)
#   /cam_video  영상 원본 (delivery_monitor가 보냄)
# 영상+소리를 합치던 이전 /cam 은 합치는 과정에서 몇 초씩 지연되어 없앴습니다.
# 되돌리기: cp ~/mediamtx/mediamtx.yml.before_split ~/mediamtx/mediamtx.yml && sudo systemctl restart nugo-mediamtx
set -euo pipefail
MTX_YML="$HOME/mediamtx/mediamtx.yml"
cp "$MTX_YML" "$MTX_YML.before_split"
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
sudo systemctl restart nugo-mediamtx
sleep 1
sudo systemctl restart nugo-monitor   # 영상 전송을 새 MediaMTX에 다시 연결
echo "적용 완료. 20초 뒤 확인하세요."
echo "  영상: https://<pi-이름>.<tailnet>.ts.net/cam"
echo "  소리: https://<pi-이름>.<tailnet>.ts.net/cam_audio"