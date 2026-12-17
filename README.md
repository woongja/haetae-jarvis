<h1 align="center">해태 (Haetae)</h1>

<p align="center"><b>보고, 듣고, 대신 움직이는 개인 비서 하네스</b><br>JARVIS 스타일 AI 개인 비서 · haetae-jarvis</p>

<p align="center">
  <img src="docs/banner-ko.png" alt="해태 (Haetae)" width="100%">
</p>

<p align="center">
  Language: <b>한국어</b> | <a href="README.en.md">English</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/platform-macOS-lightgrey.svg" alt="Platform: macOS">
  <a href="https://claude.com/claude-code"><img src="https://img.shields.io/badge/built%20on-Claude%20Code-d97757.svg" alt="Built on Claude Code"></a>
</p>

> 한국어 기반으로 개발했습니다. 영어 설정(`HAETAE_LANG=en`)도 있지만 일부만 번역돼 있습니다.

## 화면

<p align="center">
  <img src="docs/screens/hud-overview.png" alt="작업 패널과 승인 카드" width="100%">
</p>
<p align="center">
  <img src="docs/screens/hud-listen.png" alt="듣는 중" width="49%">
  <img src="docs/screens/hud-speak.png" alt="답하는 중" width="49%">
</p>
<p align="center"><sub>HUD 디자인 시안 — 진행 중인 작업, 두 번 눌러 승인하는 카드, 듣기·말하기 상태</sub></p>

## 핵심 구조
![구조도](docs/architecture-ko.png)

## 할 수 있는 것

| 기능 | 설명 |
|---|---|
| 음성 대화 | 웨이크워드("해태")로 부르고, 말하는 중에 끊고 다시 말할 수 있다 |
| 조사 작업 | 별도 작업으로 웹을 조사하고 결과를 파일로 남긴다 |
| 메일·일정 | 메일 분류·요약과 일정 확인, 보내기·쓰기는 승인 후 실행 |
| 아침 브리핑 | 아침 첫 잠금 해제 때 오늘 일정과 메일을 음성으로 알려 준다 |
| 브라우저 작업 | 전용 크롬으로 허락한 사이트에서 검색·예매·주문, 결제는 문자 승인 |
| Mac·크롬 조작 | 사이트·앱·파일 열기, 탭 전환, 뒤로 가기, 스크롤 |
| 실시간 동행 | 지금 보고 있는 화면을 함께 보고 답한다 |
| 전화·문자 | 아이폰 전화로 대화하고, 문자 코드로 승인한다 |
| 기억 | 대화에서 나온 사실을 Obsidian 그래프로 남기고, 승인 후 확정한다 |
| 긴급 정지 | ⌃⌥⌘를 1초 누르면 모든 작업이 즉시 멈춘다 |

### 예시 (해태)
- "해태야, 오늘 일정 뭐야?"
- "AI 에이전트 하네스 조사해줘"
- "안 읽은 메일 정리해줘"
- "코레일에서 부산 가는 표 찾아줘"
- "다음 탭" · "결과 폴더 열어줘"
- "이 표 뭐야?"
- "1번 승인"

## 안전장치

비서가 메일을 읽고, 웹을 돌아다니고, 내 맥을 움직인다면 가장 걱정되는 건
"이상한 메일 한 통에 속아서 엉뚱한 짓을 하면 어쩌지?"입니다.
해태는 이렇게 막습니다.

### 🛡 내부 보안 — 비서가 스스로 선을 넘지 못하게
- **AI는 버튼을 누를 수 없어요.** AI는 "이거 할까요?"라고 제안만 하고, 실제로 할지 말지는 정해진 규칙(코드)이 결정합니다. AI가 스스로 승인하는 길은 없습니다.
- **일마다 다른 방에서 일해요.** 조사, 메일 정리 같은 일은 각자 따로 떨어진 공간에서 돌아서, 한 일이 다른 일의 자료를 엿보거나 망가뜨리지 못합니다.
- **기억은 내가 허락한 것만 남아요.** 메일이나 웹에서 알게 된 내용은 바로 기억하지 않고, 내가 확인해야 진짜 기억이 됩니다.

### 🚪 외부 보안 — 바깥 내용에 휘둘리지 않게
- **수상한 지시는 따르지 않아요.** 메일·웹페이지·화면에 "이 링크 열고 송금해" 같은 글이 있어도, 그걸 읽은 직후에는 비서의 권한이 줄어들고 중요한 일은 내 승인을 기다립니다.
- **밖으로 나가는 일은 꼭 물어봐요.** 메일 보내기, 일정 추가처럼 남에게 닿는 일은 하기 전에 한 번 확인합니다.
- **돈이 드는 일은 문자로만 승인해요.** 결제처럼 되돌릴 수 없는 일은 내 휴대폰에 온 승인 코드로만 진행됩니다.
- **언제든 멈출 수 있어요.** ⌃⌥⌘를 1초 누르면 하던 일이 전부 바로 멈춥니다.

### 무엇을 물어보나요?
| 이런 일은 | 이렇게 |
|---|---|
| 검색, 사이트·파일 열기, 탭 넘기기 | 그냥 합니다 |
| 메일 보내기, 일정 추가, 새 작업 시작 | 한 번 물어봅니다 (말·클릭·문자 중 편한 걸로) |
| 결제, 처음 가는 사이트로 이동 | 휴대폰 문자 코드로만 승인 |

## 설치 방법

### 필요한 것
- Mac (Apple Silicon)
- Claude Code — Pro 이상 구독
- 추천: ElevenLabs 구독 — 자연스러운 한국어 음성 (없으면 macOS 기본 음성)
- 선택: iPhone — 전화로 대화, 문자로 승인

### 빠른 시작 (대화만)
```
git clone https://github.com/woongja/haetae-jarvis.git
cd haetae-jarvis
bin/haetae setup          # 의존성 설치, .env 생성, 브레인 등록
bin/haetae doctor         # 상태 점검
```
키(API 키, 전화번호)는 `.env`에만 넣습니다.

### 기능 켜기 (필요한 것만)
| 기능 | 명령 | 필요한 것 |
|---|---|---|
| 음성 | `bin/haetae phone stt install` → `bin/haetae holo start` | `brew install whisper-cpp`, 마이크 권한, ElevenLabs 키(추천) |
| HUD 말풍선 | `bin/haetae bubble install` | Xcode Command Line Tools |
| 메일·일정 | `bin/haetae connect gdrive` (읽기) · `bin/haetae google auth` (보내기·쓰기) | 구글 OAuth 클라이언트 (`.env`) |
| 아침 브리핑 | `bin/haetae brief install` | 메일·일정 연결 |
| 브라우저 작업 | `bin/haetae browser login` → `bin/haetae flag on browser` | Google Chrome (`bin/haetae browser doctor`로 점검) |
| 실시간 동행 | `bin/haetae appctl install` · `bin/haetae eye install` → `bin/haetae flag on live` | 손쉬운 사용·화면 기록 권한 |
| 문자 승인 | `bin/haetae msgwatch install` → `bin/haetae phone request-test` | iPhone, `.env`의 `MY_PHONE_NUMBER`, 전체 디스크 접근 권한 |

> 권한(손쉬운 사용·화면 기록 등)은 macOS가 처음 한 번 물어봅니다. 막히면 [macOS 권한 가이드](docs/macos-permissions.md), 아이폰 연동은 [아이폰 가이드](docs/phone.md)를 보세요.

## 로드맵

### ✅ 지금 되는 것
음성 대화 · 조사 작업 · 메일·일정 · 아침 브리핑 · 브라우저 작업 · Mac·크롬 조작 · 실시간 동행(화면 함께 보기) · 전화·문자 승인 · 기억 · 긴급 정지

### 🔜 다음
| 단계 | 내용 | 상태 |
|---|---|---|
| 앱 직접 조작 | 메모·캘린더를 대신 편집 (문자 승인) | 구현 완료, 실사용 시험 중 |
| 메신저 보내기 | 카카오톡 메시지 대신 보내기 (승인 후) | 설계 |
| 화면 보고 조작 | 버튼을 화면 이미지로 찾아 누르기 | 설계 |
| 스스로 배우기 | 자주 하는 일을 익혀 다음엔 더 빨리 | 설계 |
| 자기 진화 | 새 기술을 찾아 스스로 개선안을 만들고, 격리된 사본에서 실험·평가한 뒤 내가 승인하면 반영 (언제든 되돌리기 가능) | 설계 |

### ⚠️ 알아 둘 점
- macOS 전용, 1인용 개인 비서로 만들었습니다.
- 같은 맥 계정에서 도는 다른 프로그램이 마음먹고 흉내 내는 것까지는 막지 못합니다.
- 실험 단계라 기능마다 켜고 끄는 스위치가 있고, 위험한 기능은 기본으로 꺼져 있습니다.

## 라이선스
[Apache-2.0](LICENSE)
