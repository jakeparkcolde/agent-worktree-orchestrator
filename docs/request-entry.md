# 자연어 작업 진입

총괄 에이전트가 사용자 문장에서 **대상 저장소와 구체적인 목표**를 읽고,
`awo request`가 등록된 이름·별칭을 매칭하고 Git 상태를 확인한다.
기본 명령은 모델을 호출하지 않는다. 원문만으로 작업 목적을 추측하지 않고,
총괄 에이전트가 확인한 목적을 `--goal`로 전달한다.

선택적으로 `--advise jev`를 붙이면 애매한 프로젝트·기존 목표에 대해서만
외부 Jev API의 후보 추천을 별도 `advisory` 필드로 받는다.
요청문이 외부로 전송되는 명시적 opt-in이다. 추천이 `action`이나 선택을
변경하지 않으며 `--apply`와 함께 사용하면 추천 호출을 생략한다.
키·전송 범위·상태·총괄 확인 및 롤백은 [Jev 추천 안내](jev-advice.md)를 따른다.

제한운영 기간에도 애매한 프로젝트/기존 목표에만 명시적으로 추천을 요청한다.
명확한 요청과 apply는 API를 호출하지 않는다. 총괄은 실제 후보를 검토한 뒤
반환된 `advisory.trial.event_id`에 `awo jev-trial feedback EVENT_ID --result
accepted|corrected|uncertain`으로 판단을 기록한다. 추천을 자동 채택하지 않는다.
합성 연결 테스트에는 `--advice-cohort smoke`를 붙인다. 기간 만료 후에는 추천 호출이
차단되며 자동 실행·기간 연장·사용 확대 권한은 생기지 않는다.

## 등록과 호출

기존 `projects.yaml` 형식을 유지하며 `aliases`는 `|`로 나눈 문자열이다.
호출 위치와 무관하게 같은 설정 파일을 쓰려면 `AWO_PROJECTS_FILE`을 지정한다.
개인 경로를 포함한 설정은 Git 무시 대상이다.

```yaml
projects:
  agents:
    path: "/absolute/path/to/agents"
    aliases: "나의 카카오 비서|카카오 비서|카카오"
    base_ref: "origin/main"
    max_worktrees: 3
    default_agent: "codex"
    merge_policy: "manual"
```

`AWO`는 호출 접두사이므로 프로젝트 매칭에서 제외한다. AWO 저장소 자체를
고르려면 `--project awo` 또는 `오케스트레이터` 같은 별칭을 사용한다.
복수 저장소가 매칭되면 `needs_project`와 후보를 반환한다. 총괄 에이전트는
사용자에게 대상을 확인하고 `--project KEY`로 명시한다.

```bash
AWO_PROJECTS_FILE=/absolute/path/to/projects.yaml /absolute/path/to/bin/awo \
  request 'AWO 카카오 비서 관련 작업하고 싶다'
```

이 문장에는 구체적인 목표가 없으므로 `needs_goal`을 반환한다. 사용자에게
어떤 기능이나 문제를 작업할지 묻는다. 저장소 언급만으로 생성하지 않는다.
목표가 있으면 다음 명령으로 먼저 기존 작업과 변경 파일을 살핀다.

```bash
./bin/awo request 'AWO 카카오 비서' --goal '미답 질문 오탐 수정'
```

출력은 항상 JSON이다. `worktrees`에는 경로·브랜치·미커밋 상태·기준 대비
변경 파일이 있고, `known_goals`에는 검증된 기존 목표 연결이 있다.
미리보기는 fetch나 메타데이터 저장을 하지 않으므로 기준 ref가 오래됐을 수 있다.
`--apply`에서 origin을 가져오고 Git 상태를 재검사한다.

| action | 총괄 에이전트의 다음 행동 |
| --- | --- |
| `needs_project` | 대상 경로/이름 확인 후 등록 또는 `--project` 지정 |
| `needs_goal` | 구체적인 작업 목적 질문 |
| `needs_worktree` | 기존 작업 확인 후 `--worktree PATH` 또는 `--new-goal` 지정 |
| `reuse` | `--apply`로 연결을 기록하고 반환 경로에서 작업 재개 |
| `create` | 독립 목표와 파일 중복 여부를 확인한 뒤 `--apply` |
| `blocked` | 원인을 해결한 뒤 재검사; 삭제나 강제 초기화 금지 |

같은 목표는 Unicode NFKC·대소문자·공백을 정규화하여 비교한다. 표현이 다른
동일 목표인지 판단하는 일은 총괄 에이전트가 맡는다. 동일 목표라면 기록된
목표 문구를 `--goal`에 재사용한다. 미등록 worktree는 브랜치 이름만으로 같은
목표라고 간주하지 않는다. 변경과 요구사항을 확인한 뒤 다음과 같이 연결한다.

```bash
./bin/awo request 'AWO 카카오 비서' --goal '미답 질문 오탐 수정' \
  --worktree /absolute/path/to/existing-worktree --apply
```

별개 목표라면 미등록 worktree를 확인한 후에만 `--new-goal`을 사용한다.
자동으로 목표가 같은 worktree를 찾으면 생성보다 재사용이 우선이며, dirty
상태와 worktree 한도 도달은 재사용을 막지 않는다. 파일은 그대로 보존한다.
진행 중 Git 작업, 잠금, 잘못된 경로·메타데이터는 작업을 막는다.

```bash
./bin/awo request 'AWO 카카오 비서' --goal '미답 질문 오탐 수정' \
  --task kakao-question-false-positive --new-goal --apply
```

생성은 기존 `awo start`를 호출한다. 설정한 `base_ref`를 명시하고 Orca
`--no-parent`로 생성한다. 한국어 목표의 기본 작업명은 안정적인 해시이며,
읽기 쉬운 이름을 원하면 `--task`로 ASCII slug를 지정한다.
`request`의 기본 `--agent none`은 작업폴더만 선택/생성한다. 거점은 반환 경로로
이동해 직접 구현하지 않는다. 승인된 독립 워커에 `--agent codex|claude`를 명시한다.
새 구현 작업을 시작할 때 사용자가 구현 방식을 아직 지정하지 않았다면(`"그냥 바로 해줘"` vs
`"개발팀 출동"` / `"오케스트레이션 개발"`), 실제 코드 수정이나 워커 배정에 들어가기 전에
작업 복잡도에 맞는 추천(`(Recommended)`)과 함께 **① 빠른 단독 구현 (단일 에이전트)** 과
**② 심층 오케스트레이션 구현 (총괄 + 구현 + 독립 검토)** 중 어떤 방식으로 진행할지 먼저 묻는다
(`/Users/koldeumaegmini/.claude/rules/implementation-mode-gate.md`).
재사용에서 agent를 명시하면 기존 start의 보수적인 연결 검사를 거친다. 정확한 기존 창으로
전환하려면 stable ID를 확인하고 `task resume PROJECT ID --agent codex`를 쓴다.

목표 연결은 대상 저장소의 공용 Git 디렉터리 아래 `awo/tasks.json`에만 저장한다.
예전 경로가 제거되거나 다른 worktree로 바뀌면 연결을 재사용하지 않는다.
`request --apply`, `start`, `task start/resume`는 같은 저장소 잠금을 쓴다.
생성 결과 미확인은 영속 기록으로 재실행을 차단한다. 직접 Orca 실행은 보호 범위 밖이다.
Orca가 실패한 뒤에는 기존 경로를 다시 확인한다. 생성된 worktree를 자동 삭제하지 않는다.
목표에는 비밀이나 고객 본문을 넣지 않는다.

<a id="temporary-orchestration-capacity"></a>

## 승인된 오케스트레이션의 임시 작업폴더 한도

`max_worktrees`는 primary를 포함한 한도이며 계속 준수한다. **사용자가 해당
오케스트레이션 목표를 위해 작업폴더를 잠시 늘리도록 승인한 경우에만** 총괄이
대상 프로젝트 한도를 일시 변경할 수 있다. 오케스트레이션 선택만으로 증설 승인을
추정하지 않는다. 영구 상향, 전역 설정 자동변경, 다른 프로젝트 한도 변경은 금지한다.
이 절차는 운영 규칙이며 CLI의 자동 증설·복원 기능이 아니다.

1. 기존 목표·worktree·사용 중인 세션·파일 중복을 확인한다. 같은 목표는 재사용하고,
   읽기 전용 독립 검토에는 추가 폴더를 만들지 않는다. `awo cleanup PROJECT`로
   정리 미리보기를 확인하되, 한도 확보를 이유로 보호된 폴더를 지우지 않는다.
2. 변경 **전에** 책임 Run에 아래 기록을 남긴다. 해당 Run의 총괄이 변경·복원과
   종료 정리를 책임진다. 이미 임시 한도를 쓰는 다른 Run이 있으면 소유자와 조율하고,
   그 임시 값을 원래 한도로 오인하거나 다른 Run의 설정을 덮어쓰지 않는다.

   | 기록 | 내용 |
   | --- | --- |
   | 목표·승인 | 대상 프로젝트, 구체적인 목표, 사용자 증설 승인 근거와 범위 |
   | 설정·한도 | 실제 사용하는 설정 파일 경로와 프로젝트 키, 원래 한도, 임시 한도 |
   | 사유 | 현재 폴더 수, 재사용/정리 판단, 추가 구현 폴더가 필요한 이유와 최소 수량 |
   | 복원 시점 | 추가 용도가 끝나는 구체적인 종료 체크포인트; 취소·배정 실패도 포함 |
   | 책임 | 책임 Run ID와 총괄, 중단 시 인계할 담당 및 다음 조치 |

3. 승인 범위 안에서 **최소 필요량만** 해당 프로젝트 `max_worktrees`에 임시 반영하고
   실제 사용 설정의 값을 재확인한다. `awo request --apply`, `awo start` 또는
   `awo task start`의 공식 경로로 생성한다. 직접 Git/Orca 생성, 별도 설정으로 한도
   우회, 보호기간 단축은 허용되지 않는다. 목표·기준 ref·잠금·세션 검사도 유지한다.
4. 기록된 시점에 원래 한도로 복원하고 실제 값을 확인한다. 취소·생성/배정 실패 때도
   복원하며, 중단되면 Run에 복원 대기 사유와 담당자를 남겨 후속 총괄이 처리한다.
   복원 전에 현재 값과 다른 Run의 사용 여부를 확인하고 충돌 시 덮어쓰지 말고 조율한다.
   남은 폴더 수가 원래 한도보다 많아도 복원을 위해 삭제하지 않는다. 초과 상태와
   보류 사유를 기록하고 한도 내로 돌아오기 전에는 추가 생성을 하지 않는다.
5. 종료 시 완료 폴더의 `awo cleanup PROJECT` 미리보기를 다시 확인한다. 삭제 권한과
   안전 조건이 확인된 정확한 대상만 `awo cleanup PROJECT --worktree PATH --apply`
   (또는 명시 승인된 `--all-safe --apply`)로 정리하고 결과를 재확인한다. 미병합·unique·
   dirty·artifact·사용 중·검사 불가 폴더와 primary는 보존한다. 최근 활동/보호기간을
   포함한 [기존 안전 조건](safety-model.md)을 우회하지 않으며 브랜치도 보존한다.
6. Run 종료 기록에 원래 한도 복원 확인, 정리 preview/apply 결과, 보존·보류 경로와
   사유, 남은 수량 및 다음 조치를 남긴다. **작업 완료는 삭제 허가나 병합 허가가 아니다.**
   정리 권한이 없다면 preview와 보류 기록까지만 진행하며, 정리를 위해 병합하지 않는다.

## agents/main을 지시 거점으로 연결하는 제안

연동 구현과 별개로 **agents 파일은 자동 변경하지 않는다.** 새 대화에서도
자연어 호출을 발견하려면 agents의 `AGENTS.md`에 아래 지침을 추가해야 한다.
실제 CLI와 설정 파일 경로를 확정한 후 적용할 문구다.

```markdown
## AWO 작업 라우팅

사용자가 “AWO … 작업하고 싶다”라고 하면 AWO 저장소의
docs/request-entry.md와 skills/git-orchestrator/SKILL.md를 읽는다.
고정된 AWO_PROJECTS_FILE과 AWO CLI 절대 경로를 사용한다.
“나의 카카오 비서”와 “카카오 비서”는 agents 저장소의 카카오 작업 별칭이다.
대상 또는 구체적 목표가 불명확할 때만 질문한다.
awo request로 기존 목표·worktree·변경 파일을 확인한다.
동일 목표는 기존 worktree를 재사용한다. 독립 목표만 --apply로 생성한다.
새 구현 작업에서 사용자가 구현 방식(단독 vs 오케스트레이션)을 아직 지정하지 않았다면,
구현 전에 복잡도 기반 추천과 함께 빠른 단독 구현 / 심층 오케스트레이션 구현 선택지를 먼저 묻는다.
main은 배분 거점으로 유지하며, 실제 코드는 정확한 경로에 연결된 독립 워커만 수정한다.
외부 저장소 작업에는 그 저장소의 AGENTS.md를 적용한다.
카카오 작업에서는 기존 읽기 전용 검토 규칙과 요청의 범위를 확인한다.
명시적으로 구현을 요청받은 경우에만 해당 작업 worktree에서 수정한다.
```

이 지침은 각 저장소 규약을 대체하거나 포괄적인 수정 권한을 부여하지 않는다.
연동 문구가 적용되기 전에는 사용자가 직접 AWO 문서/명령 경로를 제공하거나
이미 이를 읽은 대화에서 호출해야 한다. CLI 변경만으로 새 대화의 지침이
자동 설치되지는 않는다.

## 원격 없는 로컬 저장소

원격이 하나도 없는 저장소는 `base_ref: "main"`처럼 실제 로컬 브랜치를
명시하면 `request --apply`와 `start`로 작업할 수 있다. 원격이 설정돼 있다면
기존처럼 origin fetch가 필수다. origin 장애나 origin 대신 다른 원격만 있는
상태를 로컬 모드로 조용히 대체하지 않는다. 로컬 모드에는 원격 최신성·백업
보장이 없다. audit/status/finish/cleanup의 원격 전제는 별도로 유지된다.

## 접두어 없는 명시 의도와 관련된 독립 작업

AWO 접두어는 필수가 아니다. 기존 작업 중 사용자가 명시한 의도를 다음처럼 라우팅한다.

- “을지로도 나중에 해보자”: `task add PROJECT '을지로 변화' --related-to 성수동_ID`만 실행.
- “새 주제로 따로 열어줘”: 관련 task add 후 **새 ID**로 `task start PROJECT ID --agent codex`.
- “성수동으로 돌아가자”: 정확한 **기존 ID**로 `task resume PROJECT ID --agent codex`.

아이디어 언급만으로 창을 생성하지 않는다. 새 주제를 명시하면 의미 유사성/Jev 추천으로
기존 목표 재사용으로 뒤집지 않는다. 관계는 같은 프로젝트 stable ID 연결이며 Git parent나
stacked 작업이 아니다. 기존 미완료 변경/전체 대화를 자동 복사하지 않는다. 기존 작업을
종료/보관할 필요도 없다. 대상/의도가 불명확한 경우에만 확인한다.

[상세 CLI 안내](work-lifecycle.md)와 [AWO 전용 거점 템플릿](../examples/awo-hub/AGENTS.md)을
검토 후 수동 설치한다. 기존 프로젝트/전역 지침은 자동 수정하지 않으며 이미 실행 중인
세션의 자동 reload를 주장하지 않는다.

“이거 더 고치자”는 같은 ID를 유지한다. “여기까지 접어두자”는 next/validation을
인계하고 명시 승인된 안전 종료 `task park --close`를 거점에서 수행한다. 기본 park는
닫지 않는다. 실행 중/unknown/복수 세션이나 보존을 확인할 수 없으면 닫지 않는다.
종료 전 공식 tui-idle/read-screen과 인계 저장 성공, 종료 직전 재검증이 필요하다.
강제 종료/자동 커밋/프로세스 kill/worktree 삭제로 대신하지 않는다.

## 계획 및 문맥 추천을 통한 선택

`awo task suggest KEY --goal GOAL --current-task ID --context TEXT`는 로컬 휴리스틱 후보와
근거만 반환한다. auto 추천은 저장 권한이 아니므로 --apply하려면 명시 intent가 필요하다.
현재 작업과 입력 목표가 다른 자동 “이어서” 해석은 needs-choice다. 정확한 기존 ID에 명시
--intent reuse를 선택하거나, 독립 아이디어에 --intent separate/later를 사용한다.
명확한 사용자 의도는 총괄이 해당 intent로 전달하고 애매할 때만 질문한다.

separate/later --apply는 폴더 없는 아이디어만 저장한다. 동일 요청 재시도는 같은 카드로
수렴하며 의도적인 새 카드에는 다른 --request-id를 사용한다. 시작은 반환된 ID의 task start다.
계획 수정은 task plan/update의 --later/--date(KST 날짜)/--next와 대응하는 --clear-*로 한다.
알림·예약 실행은 없다. 자세한 예제는 [계획·아이디어 안내](work-lifecycle.md)를 따른다.
