# 압력 연동 Temporal 딜레이 스캔

`run_sequence.bat`를 실행하면 계획과 필요한 원본 저장 공간을 확인할 수 있습니다. 실장비 촬영에는 설치된 카메라·DG 설정, 두 MFC/CPT 채널의 설정과 등록된 압력 보정표, 새 출력 폴더가 필요합니다. `--settings-path`와 `--data-dir`로 설치 위치를 지정할 수 있습니다.

```bat
run_sequence.bat --execute --output "%USERPROFILE%\Documents\Mothership_Run_001"
```

- 레시피 `sequences/pc06_500mbar.json`의 `pressure_targets_mbar` 순서로 진행합니다. 숫자 하나는 두 채널에 같은 압력을 적용합니다. `[200, 300]` 형태의 항목은 MFC1과 MFC2 순서로 해석합니다. 두 CPT의 목표 압력을 각각 확인하고 AUTO로 유지합니다. 기본 목표는 500 mbar이며 첫 촬영 전에 양쪽 압력이 ±1.3 mbar 안에서 10초 연속 유지되어야 합니다.
- 기본 레시피는 0–16 ms를 0.5 ms 간격으로 스캔합니다. 각 딜레이는 두 카메라를 한 번 시작해 60 Hz로 60초 레퍼런스를 촬영하고, 분사 전 압력을 다시 확인합니다. AB와 CD의 100 ms 펄스는 두 번째 DG 명령 후 `1000 − 딜레이` ms에 동시에 시작합니다. 기본 분사 횟수는 딜레이당 50회이며 펄스 사이 주기는 2.1초입니다.
- 06번 PC의 `dual_valve` 배선에서 AB·CD는 밸브, EF·GH는 카메라입니다. DG는 카메라 시작 단계에 AB·CD를, 분사 단계에 EF·GH를 폭 0으로 설정합니다. 실제 출력 에지는 장비에서 별도로 측정합니다.
- 각 딜레이는 두 카메라의 12비트 페이로드를 `continuous/frames.packed` 한 파일에 순서대로 기록합니다. `continuous/frames.jsonl`에는 카메라 시각, 프레임 위치, 길이와 SHA-256을 기록합니다. 저장과 기록 확인이 끝나면 다음 딜레이로 넘어갑니다.
- 매 딜레이 촬영 전에 D:, E:, F: 순서로 저장 가능 여부를 확인합니다. 사이클의 예상 기록량과 6 GB 중 큰 값에 1 GB 여유분을 더해 검사합니다. 저장 공간이 부족하거나 쓸 수 없으면 다음 드라이브로 넘어갑니다. 세 드라이브가 모두 부족하면 새 촬영 시작 전에 시퀀스를 멈춥니다.
- 원본 경로는 예를 들어 `D:\Mothership_200mbar_300mbar\200mbar_300mbar_delay_0ms`입니다. 같은 조건을 다시 촬영하면 폴더 이름 뒤에 식별자를 붙여 기존 원본을 보존합니다. `--output`은 압력 기록, 정지 요청과 `scan_state.json`을 저장하는 폴더입니다. `scan_state.json`에 각 딜레이의 실제 원본 경로를 기록합니다.
- 두 카메라의 780×580 Mono12Packed 영상은 60 Hz에서 합계 약 81.4 MB/s입니다. `--recipe sequences\pc06_200_500mbar_30s_20shots.json`으로 200·300·400·500 mbar의 압력 조합 10개, 0–16 ms 1 ms 간격, 30초 레퍼런스와 딜레이당 20샷을 선택합니다.
- 압력 회복이 실패하면 시퀀스의 자동 복구 판단을 적용합니다. 실행이 끝나거나 실패하면 양쪽 MFC에 정지를 요청하고 결과를 기록합니다. 실행 루트의 `STOP_REQUESTED` 파일은 추가 트리거를 멈춥니다. 이미 DG가 시작한 펄스는 설정된 종료 시각까지 진행될 수 있습니다.

## 필요할 때 분석하기

촬영이 끝난 뒤 분석할 딜레이 폴더를 지정합니다. 이때 원본 프레임을 읽어 픽셀 배열로 풀고 위상 및 밀도 분석을 진행합니다.

```bat
.venv\Scripts\python.exe -m temporal_v162.analyze_dual "E:\Mothership_200mbar_300mbar\200mbar_300mbar_delay_0ms" --archive-root "F:\Temporal_Analysis\run_001"
```

`scan_state.json`에는 촬영 완료와 분석 대기 상태가 기록됩니다. 현재 분석 도구는 원본이 있는 볼륨에 28 GB의 작업 여유 공간이 필요합니다.
