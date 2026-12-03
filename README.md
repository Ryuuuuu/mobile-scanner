# Android UI 동선 수집 에이전트

설치된 Android 앱의 **패키지명**을 입력하면, 에이전트가 런처에서 앱을 열고 접근성 트리에 나타난 조작 후보를 수집한다. Planner는 아직 시도하지 않은 후보를 선택하고, 기기 실행기는 출발 화면과 선택자를 다시 확인한 뒤 한 번 조작한다. 관찰한 경로는 별도 재생 명령으로 앱 시작 지점부터 확인할 수 있다. 제품별 탭이나 메뉴 ID를 미리 작성할 필요가 없다.

## 실행

Python 3.10 이상, PATH에 있는 Android SDK의 `adb`, 로컬 Maestro CLI가 필요하다. `MAESTRO_BIN`으로 Maestro 실행 파일을 지정할 수 있다. 실기기 검증에 사용한 버전은 2.13.0이다. 연결된 기기가 여러 대면 `--serial`을 지정한다. [Maestro MCP 공식 문서](https://docs.maestro.dev/get-started/maestro-mcp)

실기기의 앱 상태, 화면 레이블, 재생 YAML과 결과 보고서는 로컬 `runs/`에 저장한다. 이 디렉터리는 Git 추적에서 제외한다.

```powershell
$targetPackage = Read-Host "설치된 Android 앱 패키지명"
python -m mobile_scanner discover --app $targetPackage --out runs/my-run
python -m mobile_scanner replay --out runs/my-run
python -m mobile_scanner feature-pack --out runs/my-run
```

실기기 예시는 `com.nhn.android.webtoon`이다. 기본값은 깊이와 스크롤 횟수 무제한이다. `--max-actions N`은 이번 호출만 일시정지하며, 같은 경로로 `discover --resume`을 호출하면 저장된 대기열을 이어간다. `--depth`와 `--scroll-pages`는 명시한 실행에만 적용된다. 이전 깊이 우선 버전의 결과는 `feature-pack`으로 요약할 수 있다. 새 탐색은 빈 출력 디렉터리에서 시작한다.

특정 메뉴부터 수집하려면 `discover`에 `--menu "설정"`처럼 화면에 표시된 접근성 레이블이나 리소스 ID를 준다. 중첩 메뉴는 `--menu "더보기" --menu "설정"`처럼 지정한다. 재생기에 메뉴 진입 순서와 각 도착 화면도 전달된다. 탐색 중에는 진입 과정에서 관찰한 같은 그룹의 형제 탭을 건너뛰고, 상위 화면으로 되돌아가는 전이는 범위 밖으로 기록한다. 앱이 메뉴 소속을 노출하지 않는 링크는 화면만으로 소유 관계를 판별하기 어렵다.

## 무엇을 수집하는가

기본 순서는 너비 우선이다. 깊이 1의 조작을 모두 시도한 뒤 깊이 2로 넘어간다. 같은 층 안에서는 기기 위치에서 가까운 후보를 우선한다. 방문한 화면에서도 새 컨트롤이 보이면 큐에 추가한다. 이미 처리한 후보만 있는 화면은 가지를 끝낸다. 뒤로가기·닫기·스크롤은 이동이나 복귀에 쓰이며 독립 기능 YAML을 만들지 않는다.

기능의 기준은 조작과 관찰된 도착 화면이다. 요일과 콘텐츠 제목 같은 값은 대표 동선을 고를 때 정규화한다. 실제 YAML에는 기기에서 누른 값과 도착 단서를 유지한다. 예를 들어 같은 요일 목록으로 전환하는 경로는 하나이고, 작품 상세·미리보기·회차 열람은 서로 다른 도착 동작이다. 데이터 값만 다른 경로를 사례 목록으로 내보내지 않는다. 같은 UI가 실제로 어떤 API를 호출하는지는 이 단계의 관찰 범위 밖이다.

스크롤은 움직임이 멎거나 이미 방문한 목록 위치로 돌아올 때까지 계속한다. 끝없이 로딩하는 피드에 표본화를 적용하려면 `--scroll-plateau N`을 지정한다. 새 종류의 조작 없이 N페이지가 지나면 `SCROLL_SATURATED`로 기록한다. `FRONTIER_EXHAUSTED`는 현재 접근성 UI의 대기열이 비었다는 뜻이다. 제외된 조작과 오작동, 선택한 표본화 한도는 보고서에서 따로 확인할 수 있다.

- Maestro MCP의 `list_devices`와 `inspect_screen`으로 기기와 화면을 읽는다. 압축 트리에 앱 소유권을 확인할 정보가 없을 때는 Android UI Automator의 패키지 필드로 확인한다.
- 포그라운드 앱, 액티비티, 선택된 탭·필터, 제목·컨테이너·대화상자 앵커로 화면을 구별한다. 보이는 컨트롤의 역할, 배치, 리소스 ID, 레이블로 다음 후보를 만든다. 효과가 불분명하거나 선택자가 중복되면 미확인으로 남긴다.
- 일반 컨트롤은 MCP가 방금 관찰한 유일한 대상의 영역을 ADB로 조작한다. 움직이는 콘텐츠는 Maestro MCP의 `run`에서 접근성 레이블을 다시 해석한다. 재생 파일에는 고정 좌표를 저장하지 않는다.
- 반복되는 콘텐츠는 유형별 대표 경로로 표본화한다. 깊이·스크롤 한도, 미분류 컨트롤과 계정·거래 경계를 기록한다. 실행 결과의 적용 범위는 해당 기기, 로그인 상태, 언어와 관찰 시점의 화면이다. 사용자 정의 캔버스와 접근성 트리에 노출되지 않는 분기는 미확인으로 남을 수 있다.

## 결과와 독립 재생

기능 내부를 추가로 조사할 때는 기존 실행에 `discover --resume --deepen <기능 ID 또는 이름>`을 사용한다. 저장한 진입 경로를 다시 확인하고, 같은 기기에서 확인한 하위 조작을 우선한다. 피드에서 작품이 사라져 진입이 실패하면 실패한 단계가 `expansion_results`에 남는다. 라이브 화면의 새 경로를 직접 지정하려면 `--via <메뉴 또는 콘텐츠 제목>`을 순서대로 반복한다. 새로 관찰한 경로에는 `feature-expansion`을 표시한다. 일반 탐색 대기열은 체크포인트에 유지된다.

회차·챕터 열람은 목록에 표시된 제목, 도착한 리더의 콘텐츠 영역, 활성 회차 제목을 확인한다. 리더 조작부가 숨겨져 있으면 확인된 콘텐츠 영역을 한 번 눌러 제목을 읽는다. 유료·미리보기 표시와 잠금 배지는 회차 진입의 경계다. `features.md`에는 화면 이동을 동반한 서로 다른 기능 단계 수와 실제 조작 수를 함께 표시한다.

댓글 작성·수정·삭제는 화면에서 확인한 입력란이나 관리 버튼을 `maestro-flows/observations/index.json`에 별도로 기록한다. 각 YAML은 해당 화면에 도달한 뒤 컨트롤의 표시를 검사한다. `EDITOR_VISIBLE`은 입력란, `CONTROL_VISIBLE`은 조작 버튼의 관찰 결과다. 내 댓글이 여러 개면 삭제 버튼 하나 이상이 보이는지 확인한다. 실행은 `verify-flow --out <실행 폴더> --route comment.delete`처럼 관찰 항목을 지정한다. `replay --route <route_id>`는 지정한 탐색 동선을 새로 독립 재생한다.

새 QA 실행에 `discover --qa-actions`를 지정하면 이름이 있는 버튼, 스위치, 작성 및 편집 화면도 탐색한다. 앱마다 저장된 실행 범위를 재생에도 적용한다. 삭제·지우기·초기화·계정 탈퇴·로그아웃을 나타내는 텍스트 또는 리소스 ID가 있는 조작은 실행에서 제외한다. 삭제 안내 옆에 있는 일반 확인 버튼도 이 규칙을 따른다. 접근성 정보로 의미를 판별할 수 없는 조작에는 한계가 있다.

QA 댓글 등록과 수정은 `exercise-comments --out <실행 폴더> --controls <QA 앱 바인딩.json> --case-id <케이스 이름>`으로 한 번 실행한다. [바인딩 예시](tests/fixtures/comment-controls.json)의 앱 ID와 편집기·본문·행·버튼 ID 및 표시 문구를 QA 앱에 맞춘다. 수정 버튼은 해당 행의 직접 자식이어야 한다. 수집한 댓글 입력란 진입 YAML을 사용해 화면을 연 뒤, 케이스 고유 문구를 등록하고 같은 문구가 표시된 행만 수정한다. 각 단계에서 화면을 다시 열어 목록 본문의 저장 여부를 확인한다. 결과와 독립 실행용 YAML 두 파일은 `comment-cases/<케이스 이름>/`에 남는다. 중단된 케이스도 같은 이름으로 다시 전송할 수 없다.

발굴기는 `mobile_scanner/discovery.py`, 재생기는 `mobile_scanner/replay.py`에 구현했다. 두 모듈은 기기 관찰·조작 코드를 공유한다. 재생기는 아래 네 개의 입력 파일만으로 실행할 수 있다.

| 파일 | 용도 |
| --- | --- |
| `routes.md` | 조작 순서, 목적지, 실기기 재생 결과와 탐색 공백 |
| `route-tree.html` | 새 동선을 관찰할 때마다 갱신하는 접이식 트리. 같은 화면은 첫 경로로 연결하며, 재생 후 각 가지에 판정이 붙는다 |
| `exploration.json` | 발견한 컨트롤, 미분류 항목, 대기열과 실패 사유. 탐색 재개에 사용 |
| `scope.json`, `navigation-fixture.json`, `actions.json`, `discovery.json` | 재생기에 넘기는 입력 네 개. 다른 폴더로 이 파일만 복사해도 재생 가능 |
| `navigation-replay.json` | 경로별 새 시도 ID, 실제 단계별 관찰, `MATCHED`·`DIVERGED`·`UNVERIFIED` |
| `replay.json` | [v1 재생 모듈 계약](contracts/v1/README.md)의 인수 결과 |
| `features.md`, `features.zip` | `feature-pack`이 생성한 기능 목록과 전달 묶음. 기능당 대표 YAML 1개와 해당 파일의 해시·검증 상태 |
| `maestro-flows/files/*.yaml` | 경로별 독립 Maestro Flow. 앱 시작, 메뉴 진입, 조작, 도착 확인을 포함 |
| `maestro-flows/index.json`, `maestro-flows.zip` | 현재 스냅샷의 YAML과 경로 ID, 파일 SHA-256, 체크포인트, 보완할 선택자, 재생 판정을 연결한 전달 묶음 |

### Maestro YAML 인수와 실행

발굴이 끝나면 경로마다 YAML을 발행한다. ZIP을 풀면 같은 폴더의 `index.json`에서 경로 ID로 파일을 찾을 수 있다. 각 YAML은 Maestro 단독으로 실행할 수 있으며, 접이식 동선 트리에서도 해당 파일을 열 수 있다. `READY`는 필수 입력이 모두 들어 있다는 뜻이다. 실기기에서 해당 바이트를 Maestro CLI로 실행해 성공하면 `maestro_test`에 `CLI_PASSED`가 기록된다. `syntax: VALID`는 Maestro의 파서 검사 결과다.

```powershell
python -m mobile_scanner export-flows --out runs/my-run --check-syntax
$index = Get-Content runs/my-run/maestro-flows/index.json -Raw -Encoding UTF8 | ConvertFrom-Json
$route = $index.routes | Where-Object export -eq 'READY' | Select-Object -First 1
maestro test (Join-Path 'runs/my-run/maestro-flows' $route.file)
python -m mobile_scanner verify-flow --out runs/my-run --route $route.route_id
```

이미 수집한 경로에 텍스트 해시만 있거나 스크롤 도착 지점을 식별할 단서가 부족하면 `NEEDS_BINDINGS`다. `python -m mobile_scanner hydrate-flows --out runs/my-run --limit 10`으로 기기에서 선택자를 보강할 수 있다. 직접 확인한 값은 `maestro test -e MC_VIEW_…="화면에 보이는 텍스트" 파일.yaml`처럼 전달한다. 변수 이름과 대응하는 화면·항목은 경로의 `required_text`에 있다. 모든 필수값 검사는 앱을 열기 전에 실행된다.

후속 점검 모듈은 ZIP의 `index.json`에서 경로와 YAML 해시, 앱 빌드와 초기 데이터 해시를 확인한다. `checkpoints`의 명령 번호는 YAML 명령 목록에서 1부터 센다. 운영 앱의 `CLI_PASSED`와 통제된 v1 재생의 `VERIFIED`는 독립 판정이며, 후속 점검 증적은 해당 점검 시도의 초기화 확인값과 함께 수집한다. QA 초기 데이터 자체는 ZIP 밖에서 해시로 연결한다.

`ready_for_controlled_replay`는 필수값이 채워지고 Python 독립 재생과 해당 SHA-256의 Maestro CLI 실행이 모두 성공한 경로에만 표시된다. 파일명은 `files/<route_id>.yaml`이며, 같은 경로의 내용이 바뀌면 이전 YAML의 검증 결과를 재사용하지 않는다.

YAML은 각 탭 전에 중복 선택자를 검사하고, 조작 후에는 도착 화면을 `assertVisible`로 확인한다. 텍스트 선택자가 필요하면 관찰한 UI 레이블이 파일에 들어간다. 스크롤은 관찰한 컨테이너의 화면 비율과 제스처 시간, 도착 위치를 식별할 항목을 함께 사용한다. Maestro 텍스트와 리소스 ID는 정규식이므로 관찰한 레이블을 이스케이프한다. [Maestro 선택자](https://docs.maestro.dev/reference/selectors/core-selectors) · [도착 화면 어설션](https://docs.maestro.dev/reference/commands-available/assertvisible)

일반 앱은 데이터를 유지한 채 재시작한다. 유일한 컨트롤을 다시 찾아 모든 단계의 출발·도착 상태가 일치하면 `MATCHED`다. 앱과 모의 서버의 초기 데이터를 검증할 수 없는 일반 기기에서는 v1 결과가 `INVALID_PRECONDITION`이다. 이 차이 덕분에 UI 재현을 후속 보안 점검의 통제된 증적으로 오인하지 않는다. 탐색을 재개해 스냅샷이 바뀌면 이전에 재생한 스냅샷·선택자·판정은 `history`에 보관한다.

QA 앱에서 v1 `VERIFIED`가 필요하면 `discover --fixture <JSON 파일> --reset-provider <실행 파일>`을 사용하고, 재생에도 같은 초기화 어댑터를 지정한다. 초기 데이터 JSON에는 `consent_state`가 있어야 한다. 어댑터는 표준 입력에서 실행·시도·앱 ID, 초기 데이터 파일 경로와 해시를 읽고 앱·모의 서버를 복원한다. 표준 출력으로 같은 `run_id`, `attempt_id`, `app_id`와 실제 `app_seed_sha256`, `mock_seed_sha256`, `consent_state`를 반환한다. 실행 파일은 호출자가 명시적으로 지정한다.

## 개발 검증

```powershell
python -m unittest discover -s tests -v
python contracts/v1/test_handoffs.py
```

첫 명령은 서로 다른 패키지·언어의 독립 발굴 및 재생, ID 없는 RTL 탭, 로컬 필터, 선택자 중복, 스크롤로 나타나는 메뉴와 잘못된 도착 화면을 검사한다. 두 번째 명령은 `jsonschema`가 설치된 환경에서 v1 교환 계약을 검증한다.

이번 구현을 Antigravity CLI의 Gemini 4 Neon Medium과 다섯 차례 검토했다. 피드가 갱신돼 같은 자리에 다른 항목이 오는 경우에는 실행 직전에 레이블을 다시 찾고, 도착 화면의 제목도 확인하도록 했다. 하단의 카드 목록이나 구매·저장 버튼이 탭처럼 보이는 반례를 회귀 테스트에 넣었다. 여러 메뉴가 공유하는 화면은 그 메뉴에서 실제로 도달한 경로로 기록한다.

이번 기능 단위 탐색에서는 Neon과 두 차례 검토했다. 동일한 목록의 후반부에만 기능이 있는 반례를 반영해 기본 스크롤 횟수 제한을 없앴다. 유한 여부를 알기 어려운 피드는 호출자가 표본화 여부를 선택한다. 같은 대화상자라도 소속 화면이 다르면 구분하고, 선택한 대표 경로의 재생 증적만 전달한다.
