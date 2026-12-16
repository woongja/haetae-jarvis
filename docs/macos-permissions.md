# macOS 권한 가이드

해태 자비스는 기능마다 다른 프로그램이 권한을 받습니다. 권한(TCC)은 "프로그램 파일 하나"에 붙기 때문에, 어느 파일이 받는지 알면 대부분의 문제가 풀립니다.

먼저 상태부터 보세요.

```
bin/haetae doctor          # 전체 점검 (빨간 줄이 있으면 종료 코드 1)
bin/haetae phone doctor    # 전화: 권한을 줄 파이썬 경로가 첫 줄에 나옵니다
bin/haetae eye status      # 화면 기록 권한 여부 (창을 띄우지 않음)
bin/haetae msgwatch status # 문자 승인 감시기
```

## 누가 어떤 권한을 받나

| 기능 | 권한을 받는 파일 | 권한 |
|---|---|---|
| 전화 (FaceTime 감지·수락) | `openjarvis/.venv/bin/python`의 실제 경로 (`phone doctor` 첫 줄) | 손쉬운 사용, 마이크, 자동화(System Events) |
| 음성 (Holodesk) | 같은 openjarvis venv 파이썬 | 마이크 |
| 문자 승인 (msgwatch) | 전용 복사본 `~/.openjarvis/msgwatch/venv/bin/python3.12` | 전체 디스크 접근 (chat.db 읽기) |
| 화면 함께 보기 (Eye) | `~/.openjarvis/eye/HaetaeEye.app` | 화면 기록 |
| 앱 조작 도우미 (appctl) | 전용 복사본 `~/.openjarvis/appctl/venv/…` | 손쉬운 사용 |
| HUD 말풍선 (Bubble) | `~/.openjarvis/bubble/HaetaeBubble.app` | 없음 |
| 브레인 데몬 | Homebrew `python3` | 자동화(메시지)만. 손쉬운 사용·화면 기록·전체 디스크 접근은 일부러 주지 않습니다 |

전체 디스크 접근과 손쉬운 사용은 공용 파이썬(Homebrew `python3`, 시스템 파이썬)에 주지 마세요. 그 파이썬으로 도는 모든 프로그램이 같은 권한을 얻습니다. 그래서 msgwatch와 appctl은 자기만 쓰는 파이썬 복사본을 따로 둡니다.

## 자주 막히는 곳

**권한 창이 "터미널"을 묻는다.**
터미널에서 프로그램을 실행하면 macOS는 권한 요청을 터미널 앱 것으로 여깁니다. 그러면 터미널에 권한이 붙고, 정작 launchd로 도는 프로그램은 여전히 권한이 없습니다. 앱은 직접 열어서 권한 창을 띄우세요.

```
open -n ~/.openjarvis/eye/HaetaeEye.app --args --grant
```

파이썬 파일이라면 시스템 설정 > 개인정보 보호 및 보안 > 해당 항목에서 `+`를 누르고 ⌘⇧G로 위 표의 경로를 붙여 넣어 직접 추가합니다.

**다시 설치했더니 권한이 사라졌다.**
앱이나 파이썬 파일이 바뀌면 macOS는 다른 프로그램으로 봅니다(서명 해시가 달라짐). 목록에 이름은 남아 있어도 효과가 없으니, 항목을 지우고 다시 추가하세요. `bin/haetae eye build`는 바이너리가 그대로면 파일을 바꾸지 않아서 권한이 유지됩니다. uv가 파이썬 버전을 올린 경우에도 경로가 바뀌므로 `phone doctor`로 새 경로를 확인합니다.

**launchd 작업이 멈춰 있다 (로그가 안 쌓임).**
`~/Desktop` 아래 파일을 처음 읽을 때 macOS가 확인 창을 띄우고, 백그라운드 작업은 그 창 앞에서 멈춥니다. 화면에 뜬 확인 창에 답하거나, 저장소를 `~/Desktop` 밖에 두면 피할 수 있습니다. msgwatch는 전체 디스크 접근을 **먼저** 주고 나서 `install` 하세요.

**권한을 줬는데 그대로 `not granted`.**
권한은 프로세스가 시작될 때 읽힙니다. 권한을 준 뒤 해당 기능을 다시 시작하세요 (`bin/haetae eye stop` → `start`, `bin/haetae phone uninstall` → `install` 등).

## 끄는 방법

시스템 설정 > 개인정보 보호 및 보안에서 해당 항목의 스위치를 끄면 바로 막힙니다. 기능 자체를 내리려면 각 `uninstall` 명령을 쓰세요.
