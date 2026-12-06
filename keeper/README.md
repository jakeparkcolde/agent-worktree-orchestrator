# Studio worktree keeper

독립 Python 모듈이며 AWO가 만든 작업에 한정하지 않는다. 스튜디오 전체 `~/orca/workspaces/<repo>/<task>`와 해당 원본 및 MOVED 원본 저장소, 현황판 메모와 별도 Git 스냅샷을 다룬다. AWO의 기존 명령·스케줄을 바꾸지 않는다. 설정·운영을 켜기 전 Antigravity 검수가 필요하다.

- 2026-11-06 t87 결정 당시 HERDR t1hd의 Codex가 전용 작업 폴더에서 구현했다. 이후 Studio 기본은 Herdr 작업자와 keeper 소유자 기록이며, Orca는 선택한 경우의 별도 경로다. owner=t87, task=worktree-keeper, until=2026-11-13.
- `python3 keeper/keeper.py new <primary-repo> <task> --owner <lead-terminal> --until 2026-11-13`
- `python3 keeper/keeper.py adopt <worktree-path> --task <task> --owner <lead-terminal> --until 2026-11-13`
- `new`와 `adopt`는 AWO `projects.yaml`에 원본이 유일하게 등록된 경우 같은 폴더를 AWO 작업 장부에 연결하고 작업 ID를 stderr와 Git worktree 메타데이터 `keeper.json`에 기록한다. 같은 목표로 같은 폴더를 다시 adopt해도 중복 작업을 만들지 않으며, 기존 AWO 작업과 목표가 다르면 연결하지 않는다. 등록되지 않은 원본은 경고와 함께 폴더를 보존하며 AWO 자동 정리 대상이 아니다. 손상·중복·진행 중인 AWO 기록 등으로 연결하지 못해도 폴더를 보존하고 오류를 보고한다. 새 등록 정보가 대기·실패·미등록 상태면 Keeper의 별도 자동 종료도 차단한다.
- 작업자는 변경을 커밋한 뒤 해당 ID로 `AWO_PROJECTS_FILE=~/agent-worktree-orchestrator/projects.yaml ~/agent-worktree-orchestrator/bin/awo task finish <project> <task-id> --apply --validate '<실제 검증 명령>'`을 실행해 현재 상태의 실행 검증과 완료를 기록한다. 독립 검토와 로컬 main 통합 후 총괄이 `awo cleanup <project> --worktree <정확한 경로> --apply --reviewed-cleanup --processes-checked`를 실행한다. Herdr 등록 작업은 Orca와 Herdr 세션 목록을 둘 다 확인하며 어느 쪽이든 불완전하거나 사용 중이면 정리를 거부한다. 세션 종료는 별도 감독 절차다.
- `python3 keeper/keeper.py check --dry-run`은 읽기 전용이며 보고·알림·상태 파일도 쓰지 않는다. `check`는 현황판을 총괄별로 구분해 쓰고 JSON/로그를 남긴다. 다른 pane에 메시지를 전송하지 않는다. 7일 무변화 항목만 Jake 절에 표시한다.
- `check --close`도 기본 비활성. 2026-11-20 이후 총괄이 확인한 뒤 `~/.local/state/worktree-keeper/config.json`에 `{"auto_close": true, "auto_close_after": "2026-11-20"}`를 명시해야 시도한다. 소유자 미지정, MOVED 기록이 없어 맥미니 확인이 필요한 저장소, ignored 데이터, 미확인 세션·프로세스, 열린 파일, 손상/공유 메타데이터, 변경, 로컬 main 미병합, plist 참조는 보존하며 분기는 삭제하지 않는다. 실제 작업에 사용하기 전 독립 검수와 실행 경계 재검토가 필요하다.
- `python3 keeper/keeper.py snapshot [<paths>...]`은 Git refs와 object DB에 기록하며 인덱스·HEAD·작업 파일을 바꾸지 않는다. 지정 경로가 없으면 작업 폴더, 연결된 원본, MOVED 목록, `~/orca/projects/*`, `~/*-studio`, `~/agents`, `~/system-ops`, `~/security-ops`, AWO `projects.yaml`의 유효한 Git 원본을 대상으로 한다. `~/.local/state/worktree-keeper/config.json`의 `extra_repos` 배열에 절대 경로나 `~/` 경로를 추가할 수 있다. MOVED가 없는 저장소는 스튜디오 로컬 사본만 스냅샷하고 닫기는 막으며 `맥미니 확인 필요`로 표시한다. 일별 `refs/wip/<경로해시>/<YYYYMMDD>` 7개를 보존한다. 작업 상태 커밋의 부모에 스테이징 상태 커밋을 두어 둘 다 복원할 수 있다. 첫 커밋이 없는 저장소도 HEAD를 만들지 않고 보관한다. 50MB 초과·실제 비밀 추정 파일명·유니코드 충돌·서브모듈·clean filter 파일은 생략하고 JSON에 이름/사유를 기록한다. `.env.example` 같은 예시와 비밀 관련 단어가 든 소스 코드는 보관한다. 스냅샷은 백업 장치가 아니라 같은 저장소 안의 보조 보관이다.
- 스테이징 상태는 임시 인덱스로, 작업 상태는 임시 파일로 gitleaks 검사한다. 어느 쪽에서든 발견된 경로는 두 트리에서 빼며 검사할 수 없으면 저장소 전체 스냅샷을 건너뛴다. 검사 결과에는 파일명과 규칙 ID만 남긴다. `refs/wip`은 push하지 않는다. `git push --mirror`는 금지한다. `check`는 remote push refspec과 mirror 설정을 점검한다. 스냅샷의 부모인 기존 HEAD에 이미 추적된 항목이나 기존 Git 객체는 이 검사로 제거되지 않는다.
- 작업 파일은 검사 전 임시 하드 링크를 통해 확인하고 해시가 일치하는 검사 통과 바이트만 원형 그대로 blob에 쓴다(Git의 줄바꿈 변환은 적용하지 않음). 하드 링크가 불가능하거나 파일이 바뀌면 해당 저장소 스냅샷을 건너뛴다. 심볼릭 링크 등 일반 파일이 아닌 작업 파일과 루트 `.gitleaks.toml`은 생략한다. 이전에 이미 생성된 미참조 blob은 이 조치로 지워지지 않는다.
- 기존 ref 정리: `python3 keeper/audit_wip.py --report <절대경로>`로 증거 목록을 먼저 기록한다. 중단 시 `--resume`, 완료된 검사에서 실패한 항목은 `--retry-failed`로 재검사한다. 검토 후 같은 명령에 `--apply`를 추가하면 검출된 ref만 기존 SHA와 비교해 삭제한다. 검사 실패는 삭제하지 않는다. 이 목록과 출력에는 값 대신 파일 경로·규칙 ID만 기록한다. ref 삭제는 비밀값 교체가 아니다. Git gc를 실행하지 않는다.
- `--apply`는 증거의 `review_status`가 `PASS`일 때만 동작한다. 실제 Antigravity PASS와 검수 대상 일치를 총괄이 확인하기 전에는 `pending`을 바꾸지 않는다. 부분 검사 시 누락된 저장소·ref를 증거에 명시하고 보존한다.
- 큰 저장소를 별도로 재검사할 때는 `python3 keeper/audit_wip.py --repo <저장소 루트> --scan-timeout 1800 --report <새 증거 파일>`처럼 트리당 제한을 늘린다. 새 검사의 PASS와 기존 증거는 별도로 확인한다.
- 파일명 비교는 NFC로 한다. 실제 경로는 원본 철자를 유지하고 정규화 충돌은 생략한다. My Book 백업 및 해시 검증은 이 도구가 수행하지 않는다.

## 현황판·예약 작업·훅

- 비밀 검사는 각 상태에서 HEAD와 다른 blob만 대상으로 하며, HEAD가 없는 저장소는 전체를 검사한다. HEAD 비교가 불가능하면 실패 보존한다. 두 상태가 모두 HEAD와 같으면 새 스냅샷을 만들지 않는다. gitleaks는 PATH 다음 `/opt/homebrew/bin/gitleaks`, `/usr/local/bin/gitleaks`에서 실행 가능한 일반 파일을 찾고 없으면 실패 보존한다.
- 스테이징·작업 트리가 이 작업 폴더의 최근 일별 스냅샷 두 트리와 모두 같으면 기존 ref를 보존하고 `unchanged since <ref>`를 기록한다. dry-run에서도 동일하게 판정한다.
- 미추적 폴더의 적격 파일이 50,000,000바이트 또는 2,000개를 초과하면 폴더를 통째로 제외한다. 남은 적격 미추적 데이터가 200,000,000바이트를 초과하면 큰 폴더부터 제외한다. 추적 변경은 이 두 한도로 제외하지 않는다. 설정 `snapshot_exclude`는 미추적 경로에 적용하는 저장소 상대 glob 목록이다. 제외는 백업이 아니며 현황판에 건수·크기·상위 경로를 표시한다. `snapshot --dry-run`은 비밀 검사를 포함한 계획을 JSON으로 출력하되 저장소 객체·ref·실제 인덱스를 바꾸지 않는다.

- `views-worktrees.json`은 기존 `~/.config/herdr-app/mods/studio-overview/views.json`의 `views`에 추가할 항목이다. 현재 원본을 확인해 다른 항목을 보존하고 검증한 뒤 별도 적용한다.
- `launchagents/`의 두 파일은 스튜디오 primary checkout을 가리키는 03:30 snapshot 및 04:30 check 정의다. Jake 승인에 따라 2026-11-06 스튜디오에 등록됐다. check는 총괄별 메모만 기록하며 자동 종료는 비활성이다. 첫 snapshot은 62개 성공·unborn HEAD 1개 실패였고, 수정 후 실패한 저장소만 재검증했다. 다음 정기 snapshot 성공은 아직 미확인이다.
- `hooks/moved-repo-guard`는 Jake 승인에 따라 2026-11-06 맥미니의 MOVED 실존 저장소 18곳에 pre-commit·pre-merge-commit으로 설치됐다. 설치 당시 기존 훅과 별도 `core.hooksPath`는 없었다. 새 저장소나 기존 훅이 있으면 덮어쓰지 말고 보존·연결 방식을 확인한다. 경로별 해시와 롤백은 Studio_base `handoffs/work/2026-11-06-worktree-audit/KEEPER-INSTALL-PROGRESS-20261106.md`에 기록했다.

## 라이프사이클 서브커맨드 및 위생 기능

- 모든 신규 서브커맨드는 기본이 읽기 전용/드라이런(`dry_run=True`)이며 `--dry-run`이 `--apply`/`--notify`/`--nudge`보다 항상 우선한다. 어떠한 경로에서도 `git push`를 실행하지 않는다.
- `python3 keeper/keeper.py push-check [<paths>...] [--root <dir>] [--state-dir <dir>] [--policy <file>] [--active-json <file>] [--dry-run] [--notify]`: 로컬 `refs/remotes/origin/main..HEAD` 기준으로 미푸시 커밋 수·경과일·50MB 초과 blob·금지 `.env*`·`gitleaks`(fail-closed)를 점검하고 JSON을 출력한다. 경로 미지정 시 `moved_roots() + primary_roots()`(중복 제거)를 대상으로 하며, `--notify` 지정 시(단 `--dry-run` 미지정) `overall-lead`의 빈 프롬프트가 확인된 경우에만 1회 배치 알림을 보낸다.
- `python3 keeper/keeper.py mirror [<paths>...] [--root <dir>] [--state-dir <dir>] [--mount <path>] [--dry-run] [--apply] [--verify]`: My Book TCC 안전 가드(`verify_mybook_ready`: 마운트·`VolumeUUID`·타임아웃 제한 쓰기 프로브) 통과 후 `<mount>/Studio-Vault/git-mirrors/<name>-<sha8>.git`에 `refs/heads/*`, `refs/tags/*`, `refs/wip/*`를 증분 베어 미러링한다(`--verify` 시 `git fsck --connectivity-only --no-dangling` 수행). 기본값은 `--dry-run`이며 `--apply` 명시 시에만 기록한다.
- `python3 keeper/keeper.py offload [--state-dir <dir>] [--mount <path>] [--days 14] [--dry-run] [--apply] [--hf-link-plan]`: `codex-sessions`, `codex-images`, `gemini-brain`, `claude-projects`(`.jsonl`), `hyperframes-cache`의 오래된 콜드 데이터를 `<mount>/Studio-Archive/agent-cold`로 복사·전 파일 SHA-256 대조·`SHA256SUMS`/매니페스트 기록 후 검증된 원본만 제거한다(`lsof` 점유·활성 세션·심볼릭 링크·기존 대상은 보존). `--hf-link-plan`은 `~/.cache/huggingface` 읽기 전용 이전 계획을 포함한다. 기본값은 `--dry-run`이다.
- `python3 keeper/keeper.py auto-commit [--root <dir>] [--state-dir <dir>] [--active-json <file>] [--nudge-hours 24] [--autosave-hours 72] [--dry-run] [--nudge] [--apply]`: 3단계 자율 유휴 커밋 안전 엔진. 유효 Git 메타데이터·`lsof +D` 비어 있음·활성 Herdr cwd 부재를 모두 확인한 뒤, Tier 2(24~72h)는 `--nudge` 시 소유자에게 24시간 1회 안내, Tier 3(72h+ 또는 소유자 미해석/종료 + 24h+)는 `--apply` 시 임시 `GIT_INDEX_FILE` + `gitleaks` 검사로 워킹 트리·인덱스·`HEAD`·`main`을 건드리지 않고 `refs/heads/wip/auto-save/<slug>-<YYYYMMDD>`에 격리 체크포인트(최신 7개 유지)를 저장한다.
- `python3 keeper/keeper.py close-idle-sessions [--dry-run] [--apply] [--hours <float>] [--state-dir <dir>] [--ledger <file>] [--inbox-log <file>] [--roles-json <file>] [--agents-md <file>] [--view-json <file>] [--no-inbox-log]`: 유휴 완료 로컬 에이전트 세션(`antigravity`, `claude-code`, `codex`) 자동 안전 정리. 기본 임계치는 6시간(`config.json`의 `idle_close_hours` 또는 `--hours`로 조정, `--dry-run` 기본·최우선). 총괄(`roles.json` · `Studio_base/AGENTS.md` 「현재 총괄」 표 · `ovis.pane` 「총괄」 · `board.view` · 자기 자신 `t550`/`HC_TERMINAL_ID`), 원격 머신(`macmini/...`, `macmini-1/...`, `windows/...`), 비에이전트, 개인비서(`personal-desk`/`personal-inbox`/`개인비서`/`개인 비서` 및 개인비서 스튜디오 공간 `sp8a05ed3406ca2a455b95fa559213f7b7`), 스마트 글래스·자비스 음성 연동 창(`~/.local/share/jarvis-voice/{targets.json,enabled}`), `config.json`의 `idle_close_exclude_panes`/`idle_close_exclude_spaces`, 현재 선택 탭(`~/.config/herdr-app/view.json`), 작업 중·열린 승인/질문 프롬프트·미전송 초안·자식 창·살아있는 OS 자식 프로세스(MCP 서버 서브트리 제외)·최근 화면 변동 세션은 fail-closed로 보호한다. 종료 직전 재개 ID를 추출·디스크 검증해 `<state-dir>/idle-closed-sessions.md`에 append-only(`flush`+`fsync`)로 기록하며(ID 미발견 시 스킵 & 보고), 셸 래퍼 창은 에이전트 PID만 `SIGTERM`(셸·탭 유지), 단독 에이전트 창은 같은 탭에 다른 창이 있을 때만 `hc kill`한다. 실제 1건 이상 종료 시에만 `inbox-log.md`에 메모리·스왑 전후 수치 포함 1줄을 append한다(0건 시 침묵, `hc send` 미사용).
- **`origin/main` 추적 behind 점검**: `classify()`는 브랜치의 `@{upstream}`이 `origin/main`이고 `refs/remotes/origin/main`이 존재하면 로컬 `main` 대신 `origin/main` 대비 `behind`를 계산하고 `behind_ref: "origin/main"`을 기록해 로컬 `main` 선행으로 인한 오탐을 방지한다. 그 외에는 기존 로컬 `main` 비교(`behind_ref: "main"`)를 유지한다.
- **`snapshot.log` 자동 로테이션**: `snapshot`(비-dry-run) 완료 후 `mybook_lifecycle.rotate_log()`로 `<state-dir>/snapshot.log`가 20MB 이상이면 `.YYYYMMDD-HHMMSS.gz`로 압축·검증 후 inode를 유지한 채 in-place truncate하고 최신 14개 아카이브만 보존한다(로그 파일 부재 시 안전 무시).
- **동적 총괄 해석 (`roles.py` / `active.json`)**: `write_report(..., active_path=...)`와 `check --active-json <file>`은 기존 `STUDIO_LEAD`/`CONTENT_LEAD`/`OWNER_LABELS` 기본값과 하위 호환을 유지하면서, 표준 역할 키(`overall-lead`, `worktree-lead`, `content-lead` 등) 또는 지정한 `active.json`을 통해 현재 활성 터미널 주소와 한글 역할명을 동적으로 해석한다. `resolve_overall_lead(..., hc_bin=...)`는 `active.json` 주소가 종료된 경우 Herdr의 `board.view=overview` 라이브 창으로 자동 폴백한다.
- **정기 LaunchAgent 5종 (`launchagents/`)**:
  - `com.coldbyte.worktree-keeper.auto-commit.plist` (매일 04:00 KST): `auto-commit --nudge --apply`
  - `com.coldbyte.worktree-keeper.mirror.plist` (매일 05:00 KST): `hc run --bg --no-parent --no-notify --rm` 경유 GUI Herdr 컨텍스트에서 `mirror --apply --verify`
  - `com.coldbyte.worktree-keeper.offload.plist` (매주 일요일 05:30 KST): `hc run --bg --no-parent --no-notify --rm` 경유 GUI Herdr 컨텍스트에서 `offload --apply`
  - `com.coldbyte.worktree-keeper.push-check.plist` (매일 09:00 KST): `push-check --notify`
  - `com.coldbyte.worktree-keeper.close-idle-sessions.plist` (2시간마다, `StartInterval: 7200`): `close-idle-sessions --apply`

## 현재 제한

- 15%p 주간 Codex 사용량은 프로젝트 귀속·중복 세션의 신뢰성 검증이 필요하므로 미구현.
- 검수 통과 판독은 루트 또는 `docs/PROGRESS.md`에 `Antigravity ... PASS`가 한 줄에 있는 경우만 인식하고, 파일 mtime이 마지막 검수 시각의 보수적 대용이다. 다른 형식은 놓칠 수 있다.
- 디스크 크기는 `du -skx` 할당량이다. 3개 이상 review-draft는 작업 폴더와 발견한 원본의 `projects/` 아래 최대 4단계에서 확인한다.
- LaunchAgent 설정은 XML·바이너리 plist의 모든 문자열을 NFC로 비교한다. 파싱 실패 시 텍스트를 대조하되 불완전 상태로 기록하고 자동 종료를 막는다.
- `hc`의 launch cwd 및 `lsof`는 즉시 변경될 수 있으며 소유자 불명과 오류는 닫지 않는다. 자동 종료는 다른 작업이 동시에 시작하는 경쟁을 완전히 배제하지 못한다.
- 스냅샷은 실행 시점의 작업 파일을 읽으므로 동시 쓰기 중에는 일관된 시점 보장을 못 한다. 복구 전에 두 스냅샷 트리와 제외 목록을 확인한다. 알려진 비밀 이름만 제외하며 다른 이름의 비밀은 탐지하지 못한다.
