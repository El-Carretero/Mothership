# Mothership EPICS 모의 제어 빌드

2026-12-10 갱신. 이 문서는 `--simulate` 모드 안내이다. PC01 읽기 전용
운영 서버와 현장 시험의 범위·제약은 [README](../README.md)를 참조한다.

## 실행

검증 환경은 Windows / Python 3.13 / Node 24 / Edge이다. 저장소 루트에서:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-server-dev.txt
cd control_ui
npm ci
npm run build
cd ..
.\run_epics_simulation.bat
```

브라우저에서 `http://127.0.0.1:8765`를 연다. 제어권을 가져온 뒤 압력·유량
화면에서 CH1과 CH2를 연결하고 IDLE을 확인한다. 시퀀스 화면에서 레시피를
검증하고 모의 실험을 시작한다. 기본 레시피는 2/2 mbar, 지연 1조건, 펄스 1개,
기준 영상 0.25초이며 카메라당 202프레임을 저장한다.

실험 데이터 화면에서 저장된 두 영상을 확인하고 대표 프레임 분석을 요청할 수 있다.
기준 시간을 60초로 바꾸거나 여러 압력 쌍·지연 조건을 지정할 수도 있다.
큰 레시피는 실제 경과 시간과 디스크 공간을 사용한다.

종료는 실행 창의 Ctrl+C, 또는 데이터 폴더에 `SHUTDOWN` 파일을 생성한다.
출력 중단은 화면의 **전체 중단**이며, 종료와 구분한다. 런처는 자식 프로세스를
감시하며 하나가 종료되면 다른 프로세스에도 종료를 요청한다.

`--simulate`는 실제 장비를 열지 않으며 LAN 공개를 거절한다. 실제 상태 조회는
별도의 `--monitor-config` 모드이다. 두 모드 중 하나를 명시해야 시작할 수 있다.

## 구조와 기존 코드 재사용

```text
React 화면 ─HTTP─ FastAPI 게이트웨이 ─EPICS CA─ IOC / Runtime
                          │                       ├─ app_core.Engine(demo=True)
                          │                       ├─ PressurePreparation
                          │                       ├─ run_continuous.execute
                          │                       │    ├─ SimDG / SimPair
                          │                       │    └─ 기존 PackedWriter
                          │                       └─ 별도 분석 프로세스
                          └─ 실험 파일 읽기           └─ dualcam.analysis.analyze_pair
```

- GUI는 `control_ui`의 다섯 화면으로 대체했다. Qt/PySide, 기존 GUI와 Vimba SDK는
  새 실행 경로에서 로드하거나 실행하지 않는다.
- 기존 `app_core.Engine`의 MANUAL/AUTO, AutoScan, 요청/ACK/실측 구분, CPT stale
  검출, 정지 확인, SQLite 기록을 사용한다. 두 채널을 노출하고 CH3은 비활성이다.
- 기존 `PressurePreparation`이 압력 안정화와 밸브 직전 압력 검증을 담당한다.
- 기존 `run_scan.make_plan`, `run_continuous.execute`, `PackedWriter`를 사용한다.
  기준 프레임 저장 확인, 카메라 시작/밸브 트리거 분리, 프레임 개수 검증과
  SHA-256 기록을 그대로 수행한다.
- 기존 촬영 코드의 변경은 선택적 `writer_factory` 주입 지점뿐이다. 기본 호출은
  기존 PackedWriter를 그대로 사용하며, 새 지점은 저장 실패 주입에 사용한다.
- 기존 GUI 파일은 회귀 비교와 원본 보존을 위해 저장소에 남겨 두었다. 새 UI의
  런타임 의존성이 아니다. 장비 프로토콜을 웹 화면에 복사하지 않았다.

## 명령·제어권·중단

모든 변경 명령은 `POST /api/commands` → `MS:SIM:CMD:SUBMIT` → IOC를 통과한다.
HTTP 게이트웨이는 Engine 객체를 갖지 않는다. 명령에는 UUID 요청 ID와 클라이언트
ID가 필요하다. 명령은 `accepted → running → completed/rejected/failed/stopped`
상태로 추적한다. 접수와 장비 동작 완료는 같지 않다.

SQLite 명령 원장에 요청과 결과를 기록한다. 같은 ID·같은 본문은 기존 결과를
돌려주고, 같은 ID·다른 본문은 거절한다. 재시작 시 미완료 요청은 `interrupted`로
바꾸며 자동 재실행하지 않는다. 브라우저도 통신 실패 후 촬영 명령을 재전송하지
않고 기존 요청 ID의 결과만 조회한다. 한글 이름은 CA CHAR 파형에 ASCII 이스케이프
JSON으로 보내 Windows/CA 문자열 인코딩 차이를 피한다.

한 탭만 15초 제어권을 보유하며 4초마다 갱신한다. 갱신이 끊기면 전체 중단한다.
이 빌드에서는 시퀀스도 제어권 만료 시 중단한다. 무인 운전은 제공하지 않는다.
다른 탭은 관찰할 수 있고 전체 중단은 제어권 없이 요청할 수 있다.

중단은 시퀀스 취소와 대기 명령 세대 무효화를 수행한다. 중단 이전에 접수된
시작 명령이 뒤늦게 출력 시작을 일으키지 못한다. MFC 정지 여부는 별도
`STOP_CONFIRMED`와 신선한 유량 readback으로 판단한다. 이미 시작한 DG 유한
버스트의 물리적 즉시 차단을 의미하지 않으며, 관련 불확실성은 보고서에 보존한다.

압력 제어 시퀀스는 압력 채널을 독점한다. 독립 촬영 모드는 현재 압력 운전을
유지하고 수동 설정 적용/출력 시작을 허용한다. 동시 촬영이나 촬영 중 연결
해제는 거절한다. 압력 오류는 독립 촬영도 중단시킨다.

## 주요 PV와 API

EPICS 서버는 기본 TCP/UDP 6064와 loopback 주소만 사용한다. CA 클라이언트의
주소 자동 검색을 끄고 `127.0.0.1:6064`만 설정한다. 웹 서버는 8765이며 포트는
명령행 `--port`, `--ca-port`로 바꿀 수 있다. 접두사는 `MS:SIM:`으로 고정한다.

| PV 접미사 | 의미 |
|---|---|
| `SYS:SIMULATED`, `SYS:HEARTBEAT` | 모의 빌드와 갱신 카운터, 읽기 전용 |
| `SYS:SNAPSHOT` | 채널·실험·제어권·저장 공간 JSON |
| `CMD:SUBMIT` | 검증된 JSON 명령 쓰기 |
| `CMD:RESULTS` | 최근 요청 결과 JSON |
| `CMD:LOOKUP`, `CMD:LOOKUP:RESULT` | 요청 ID의 영속 결과 조회 |
| `STOP:REQUEST` | 1을 쓰면 전체 중단 요청 |
| `CH1:CPT:P`, `CH2:CPT:P` | 모의 압력 mbar |
| `CHn:CPT:AGE`, `CHn:CPT:VALID` | 측정 신선도 |
| `CHn:MFC:FLOW:REQUESTED`, `ACK`, `RBV` | 요청·ACK·실측 유량 |
| `CHn:MFC:STOP_CONFIRMED`, `CHn:STATE` | 정지 확인과 채널 상태 |
| `RUN:STATE`, `RUN:ID`, `RUN:PROGRESS` | 시퀀스 상태와 완료 사이클 비율 |

`CHn`은 CH1 또는 CH2이다. 숫자 PV의 측정 불가 값은 NaN, JSON에서는 null이다.
PV 연결 여부만으로 측정 유효성을 판단하지 않는다. UI는 0.5초 간격 HTTP 조회를
사용하며 게이트웨이는 실제 CA로 상태를 읽는다. WebSocket/PVA는 사용하지 않는다.

주요 HTTP 경로는 `/api/state`, `/api/commands`, `/api/commands/{id}`,
`/api/recipes/validate`, `/api/runs`, `/api/runs/{id}`, `/api/runs/{id}/preview/{role}`이다.
허용되지 않은 필드·숫자 범위·NaN·불일치 페이로드는 거절한다. 외부 Origin과
임의 Host의 요청을 거절한다. 이는 loopback 모의 환경이며 운영 사용자 인증이나
LAN 접근 제어를 대신하지 않는다.

## 데이터와 분석 범위

`simulation-data/commands.sqlite`는 요청 원장, `pressure/`는 기존 압력·유량
기록이다. `runs/{UUID}/`에는 변경되지 않는 `recipe.json`, 상태 `manifest.json`,
`condition-*/pressure_summary.json`, `condition-*/cycle-*/run_report.json`,
`continuous/frames.packed`, `continuous/frames.jsonl`이 들어간다. 원장에 프레임 ID,
장비 역할, 명목 시간, 모의 카메라 timestamp, 파일 offset/길이와 SHA-256을 남긴다.

분석은 별도 프로세스에서 완료된 각 사이클의 **첫 기준 프레임과 마지막 프레임**을
비교한다. 원본 해시를 검증하고 기존 위상·밀도 분석 함수를 호출하여
`analysis/{요청 UUID}/`에 NPZ·PNG·메타데이터를 저장한다. 이전 결과는 덮어쓰지 않는다.
현재 UI는 원본 미리보기, 대표 프레임 위상 영상과 분석 기록을 제공한다. 전체 프레임 일괄 분석·기존 모든
Temporal 분석 도구의 화면화·과거 SQLite 기록의 탐색/CSV 내보내기는 이번 범위에
포함되지 않는다. 기존 분석 코드는 저장소에 그대로 있다.

모의 영상은 **128×96 Mono12Packed**, 명목 60 Hz이다. 실제 카메라의 780×580
성능, USB 안정성, 네트워크 처리량, 실제 DG 출력 파형, 절대 타이밍, 광학 교정과
과학적 분석 정확도를 검증한 결과가 아니다. 모의 DG는 물리적인 파형을 생성하지 않는다.
실제 장비 제어를 이 모의 화면에서 활성화하는 옵션은 없다.
현장 시험과 읽기 전용 운영 모니터의 범위는 README에 구분되어 있다.

## 검증 재현

```powershell
.\.venv\Scripts\python.exe -m pytest tests_server -q --junitxml=validation/epics-server-tests.xml
.\.venv\Scripts\python.exe -m pytest tests_integrated/test_temporal_sequence.py tests_integrated/test_sequence_supervised_resume.py -q
# 다른 터미널에서 모의 서버 실행 후
cd control_ui
npm run build
npm test
```

서버 테스트는 테스트용 8775/6074 포트를 사용하고 종료한다. 브라우저 테스트는
8765에서 실행 중인 **이 모의 서버**를 대상으로 독립 Edge 테스트 프로필을 사용한다.
실험 데이터는 테스트 데이터 폴더에 남고 실제 브라우저 프로필은 사용하지 않는다.

검증 산출물은 실행한 PC의 로컬 파일로 보존한다. GitHub에는 시험 코드를
포함하며 모의 검사 결과를 실제 장비 전체 검증으로 해석하지 않는다.

## USB 연결안

사용자가 지정한 **장치들 → 전원형 USB 허브 → USB 연장 구간 → PC01** 구성을
기본으로 한다. 허브의 외부 전원을 사용하고 장치–허브 케이블은 짧게 유지한다.
가능하면 허브의 업스트림 케이블 자체를 적합한 길이로 선택하여 중간 접속점을 줄인다.

MFC/CPT USB–시리얼이라면 USB 3.0 대역폭보다 전원·접촉·호환성이 중요하다.
USB 3.0 허브를 사용해도 되지만 **연장기가 USB 2.0/1.1 및 허브 연결까지 지원하는지**
확인해야 한다. 일부 USB 3.0 광/액티브 연장기는 하위 속도를 전달하지 않는다.
짧은 구간은 제조사가 보장하는 케이블 길이 내에서 구성하고, 수 m 이상이면
장치·허브와 함께 지원되는 전원형 액티브/전용 연장기를 검토한다. 수동 연장선을
여러 개 이어 붙이지 않는다. 길이가 미정이므로 특정 제품이나 허용 거리는 확정하지 않았다.

USB 1.1 Full Speed/USB 2.0 High Speed의 일반 세그먼트 상한 5 m를 USB 3.0
전체에 그대로 적용하면 안 된다. 전용 CAT 케이블 연장기는 일반 Ethernet/PoE
스위치에 꽂는 장치가 아닐 수 있으므로, 명시적인 USB-over-IP 제품과 구분한다.
Manta와 DG645는 계획대로 Ethernet에 둔다.

실장 후에는 케이블 고정, 허브 전원 재투입, PC 재부팅, 장시간 수집 중 단절을
별도로 확인해야 한다. 기존 드라이버의 USB serial/location 식별 기능을 활용하여
COM 번호 변경이 장치 역할을 바꾸지 않도록 등록하는 것이 좋다.

참고: [Digi USB 길이·전원형 허브 안내](https://www.digi.com/support/knowledge-base/what-is-the-maximum-length-allowable-for-a-single),
[Icron 연장기 호환성 구분](https://www.meilhaus.de/en/spectra-3001-15.htm),
[USB 3/2/1 동시 지원 전용 연장 방식](https://www.ihse.com/us/products/icron-usb-3-2-1-raven/).
