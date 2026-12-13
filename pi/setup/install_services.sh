#!/usr/bin/env bash
# NUGO 자동 실행 설정 (Pi에서 한 번만 실행): bash install_services.sh
#
# 서비스 3개를 등록합니다. 등록만 하고 켜지는 않습니다(개발 중 수동 실행과 충돌하지 않도록).
#   nugo-mediamtx   실시간 영상 서버
#   nugo-monitor    카메라 감시 + 영상 전송 (delivery_monitor.py)
#   nugo-visitor    초인종 응대 (nugo_visitor.py)
#
# 시연/실사용 시작:  sudo systemctl enable --now nugo-mediamtx nugo-monitor nugo-visitor
# 개발 모드로 돌아가기: sudo systemctl disable --now nugo-visitor nugo-monitor nugo-mediamtx
# 월간 리포트는 1시간마다 자동 집계되며(nugo-report.timer), 이것만 바로 켜집니다.
# 상태 보기:        systemctl status nugo-visitor
# 로그 보기:        journalctl -u nugo-visitor -f
set -euo pipefail

USER_NAME="$(whoami)"
HOME_DIR="$HOME"
APP_DIR="$HOME_DIR/assistant"
MTX_DIR="$HOME_DIR/mediamtx"

# 한국 시간으로 설정 (사진 파일 이름·로그 시각)
sudo timedatectl set-timezone Asia/Seoul

sudo tee /etc/systemd/system/nugo-mediamtx.service >/dev/null <<EOF
[Unit]
Description=NUGO MediaMTX (실시간 영상 서버)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$MTX_DIR
ExecStart=$MTX_DIR/mediamtx $MTX_DIR/mediamtx.yml
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/nugo-monitor.service >/dev/null <<EOF
[Unit]
Description=NUGO 카메라 감시 + 영상 전송
After=nugo-mediamtx.service network-online.target
Wants=nugo-mediamtx.service network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python -u delivery_monitor.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/nugo-visitor.service >/dev/null <<EOF
[Unit]
Description=NUGO 초인종 응대
After=nugo-monitor.service network-online.target sound.target
Wants=network-online.target

[Service]
User=$USER_NAME
SupplementaryGroups=audio gpio video
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python -u nugo_visitor.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/nugo-report.service >/dev/null <<EOF
[Unit]
Description=NUGO 월간 리포트 집계
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python monthly_report.py
EOF

sudo tee /etc/systemd/system/nugo-report.timer >/dev/null <<EOF
[Unit]
Description=NUGO 월간 리포트 1시간마다 집계

[Timer]
OnBootSec=5min
OnUnitActiveSec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now nugo-report.timer
echo "등록 완료. 시연할 때: sudo systemctl enable --now nugo-mediamtx nugo-monitor nugo-visitor"
timedatectl | grep "Time zone"