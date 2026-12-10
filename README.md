# Mothership — EPICS Server

`epics-server`는 Windows EPICS 서버와 브라우저 화면을 보존하는 브랜치입니다.
로컬 GUI는 [main](https://github.com/El-Carretero/Mothership/tree/main)에 있습니다.
두 버전은 별도 폴더와 Python 환경을 사용하세요. 공유 제어·분석 코드와 Qt GUI
소스도 포함되지만 서버는 `epics_server`와 `control_ui`를 사용합니다.

## 실행 모드

| 모드 | 옵션 | 범위 |
|---|---|---|
| 모의 제어 | `--simulate` | loopback에서 모의 MFC/CPT·DG·카메라 시퀀스, 저장·분석 |
| 실제 상태 | `--monitor-config` | MFC 유량·CPT 압력·DG 설정·카메라 발견·Efento 환경값을 읽기 전용으로 표시 |

운영 모니터는 유량 출력·DG 트리거·촬영 명령을 제공하지 않습니다. CPT 자동 복구는
승인된 설정에 따라 포트를 다시 열고 센서를 초기화할 수 있습니다. Efento 수집·저장은
기존 앱이 유지합니다. 상태 조회 자체가 모든 장비의 장기 데이터 저장을 의미하지는 않습니다.

## 모의 화면 시작

검증 환경은 Windows / Python 3.13 / Node 24입니다. 저장소 루트에서:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-server-dev.txt
cd control_ui
npm ci
npm run build
cd ..
.\run_epics_simulation.bat
```

화면: <http://127.0.0.1:8765>. EPICS CA는 loopback 6064, 접두사는 `MS:SIM:`입니다.
모의 제어의 LAN 공개는 거절됩니다. 데이터는 `simulation-data`에 저장됩니다.
종료는 터미널의 Ctrl+C 또는 데이터 폴더에 `SHUTDOWN` 파일 생성입니다.
[모의 제어 안내](docs/EPICS_SIMULATION_KO.md)에 제어권·명령 원장·저장 형식이 있습니다.

## PC01 읽기 전용 배포

`deploy_pc01/monitor_config.example.json`을 `monitor_config.json`으로 복사하고
현장 NIC 주소, 장비 ID와 Efento 센서 목록을 입력합니다. 예제에는 실제 접속값이
없으며 CPT 초기화와 기존 zero-status 해석이 꺼져 있습니다. PC01의 승인된 설정은
로컬에 보존되어 있습니다. 웹 화면은 먼저 `control_ui`에서 빌드합니다.

```powershell
.\.venv\Scripts\python.exe -m epics_server --monitor-config deploy_pc01/monitor_config.json --data-dir monitor-data
```

실제 상태 PV 접두사는 `MS:P01:`이며 웹 명령과 PV 쓰기는 거절됩니다.
`deploy_pc01`에는 상태 서버 시작·종료, 부팅 예약 작업, 연구실 LAN 방화벽,
Efento 로그인 자동 시작과 CPT 재연결 적용 스크립트가 있습니다. PC01의 경로·호스트명·
서브넷을 전제로 하므로 다른 PC에는 설정을 검토한 뒤 적용합니다. 소스 다운로드나
브랜치 전환만으로 서비스 설치·재시작은 발생하지 않습니다.

`package_deployment.py`는 UI 빌드와 로컬 설정 준비 후 실행합니다. 생성 ZIP에는
장비 설정이 포함될 수 있으므로 Git에 추가하지 않습니다.

## 실제 시험 도구와 검증 한계

`validation/pc01_control`과 `deploy_pc01/run_*_trial.ps1`은 웹 UI와 별개인
현장 시험 도구입니다. 승인된 PC01 장비 식별자, 설정과 관리자 인계가 필요하며
일반 서버 시작 과정에서는 실행되지 않습니다. `original_settings.json`, 실행 승인용
해시 manifest, 측정 DB와 카메라 원본은 포함하지 않습니다. 시험 도중에는 상태 서버가
USB 포트를 반납하고 종료 후 읽기 전용 모니터가 복구됩니다.

2026-12-07 실제 시험은 200/500 mbar를 60초 유지한 뒤 DG 단일 트리거를 보냈으나,
CPT 기록이 755.8/862.3 mbar까지 상승해 230/530 mbar 보호 기준으로 중단됐습니다.
카메라별 4장만 저장됐고 MFC 0/OFF 응답을 확인했습니다. 전체 시험 성공이나 광학
측정 검증을 뜻하지 않습니다. CPT는 기존 환산을 사용하며 checksum은 독립 검증되지
않았습니다. USB 연결 안정성도 별도 현장 과제입니다. 실패 중 원본 요약의 촬영 횟수가
완료되지 않을 수 있으므로 `experiment.json`과 `analyze_full_system.py` 검증 결과로
트리거·영상 수를 확인합니다.

## 검사

```powershell
.\.venv\Scripts\python.exe -m pytest tests_server -q
.\.venv\Scripts\python.exe -m pytest tests_dualcam/test_pressure_capture_gate.py -q
cd control_ui
npm run build
# 별도 터미널에서 모의 서버를 시작한 뒤:
npm test
```

검사는 실제 장비 대신 모의 객체와 loopback EPICS/HTTP를 사용합니다. 브라우저 검사는
8765 모의 서버와 독립 Edge 프로필을 사용합니다. 장비 설정, 실험 데이터, 로그,
설치 ZIP과 실행 환경은 업로드에서 제외합니다. 아이콘 출처는
`deploy_pc01/assets/SOURCE.txt`에 기록했습니다.
