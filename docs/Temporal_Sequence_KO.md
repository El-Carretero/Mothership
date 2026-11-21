# 압력 연동 Temporal 딜레이 스캔

`run_sequence.bat`를 실행하면 계획과 필요한 원본 저장 공간을 확인할 수 있습니다. 실장비 촬영에는 설치된 카메라·DG 설정, 두 MFC/CPT 채널의 설정과 등록된 압력 보정표, 새 출력 폴더가 필요합니다. `--settings-path`와 `--data-dir`로 설치 위치를 지정할 수 있습니다.

```bat
run_sequence.bat --execute --output "D:\Temporal_Raw\run_001"
```

- 레시피 `sequences/pc06_500mbar.json`의 `pressure_targets_mbar` 순서로 진행합니다. 두 CPT의 목표 압력을 각각 확인하고 AUTO로 유지합니다. 기본 목표는 500 mbar이며 첫 촬영 전에 양쪽 압력이 ±1.3 mbar 안에서 10초 연속 유지되어야 합니다.
- 기본 레시피는 0–16 ms를 0.5 ms 간격으로 스캔합니다. 각 딜레이는 두 카메라를 한 번 시작해 60 Hz로 60초 레퍼런스를 촬영하고, 분사 전 압력을 다시 확인합니다. AB와 CD의 100 ms 펄스는 두 번째 DG 명령 후 `1000 − 딜레이` ms에 동시에 시작합니다. 기본 분사 횟수는 딜레이당 50회이며 펄스 사이 주기는 2.1초입니다.
- 06번 PC의 `dual_valve` 배선에서 AB·CD는 밸브, EF·GH는 카메라입니다. DG는 카메라 시작 단계에 AB·CD를, 분사 단계에 EF·GH를 폭 0으로 설정합니다. 실제 출력 에지는 장비에서 별도로 측정합니다.
- 각 딜레이는 두 카메라의 12비트 페이로드를 `continuous/frames.packed` 한 파일에 순서대로 기록합니다. `continuous/frames.jsonl`에는 카메라 시각, 프레임 위치, 길이와 SHA-256을 기록합니다. 저장과 기록 확인이 끝나면 다음 딜레이로 넘어갑니다.
- 원본을 전부 보존하므로 계획의 모든 딜레이를 더한 저장 공간이 필요합니다. 두 카메라의 780×580 Mono12Packed 영상은 60 Hz에서 합계 약 81.4 MB/s입니다. 기본 33개 딜레이에서 원본은 약 446 GB이며, 실행 계획은 메타데이터와 디스크 여유분을 포함합니다.
- 압력 회복이 실패하면 시퀀스의 자동 복구 판단을 적용합니다. 실행이 끝나거나 실패하면 양쪽 MFC에 정지를 요청하고 결과를 기록합니다. 실행 루트의 `STOP_REQUESTED` 파일은 추가 트리거를 멈춥니다. 이미 DG가 시작한 펄스는 설정된 종료 시각까지 진행될 수 있습니다.

## 필요할 때 분석하기

촬영이 끝난 뒤 분석할 딜레이 폴더를 지정합니다. 이때 원본 프레임을 읽어 픽셀 배열로 풀고 위상 및 밀도 분석을 진행합니다.

```bat
.venv\Scripts\python.exe -m temporal_v162.analyze_dual "D:\Temporal_Raw\run_001\pressure_01_500mbar\scan\cycle_001_delay_000.000ms" --archive-root "D:\Temporal_Analysis"
```

`scan_state.json`에는 촬영 완료와 분석 대기 상태가 기록됩니다. 실제 후처리 결과는 각 딜레이의 분석 요약과 아카이브에서 확인할 수 있습니다.
