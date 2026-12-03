import argparse
import html
from collections import Counter
from pathlib import Path

from .android import Android, adb, device_lease
from .discovery import Discovery
from .engine import read, sha, write
from .replay import Replay
from .route_tree import render_tree
from .flows import check_syntax, publish, verify_flow
from .feature_pack import package
from .maestro import Maestro


def cell(value):
    return (
        html.escape(" ".join(str(value).split()))
        .replace("|", "&#124;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
    )


def report(folder):
    db = read(folder / "exploration.json")
    ledger = (
        read(folder / "navigation-replay.json") if (folder / "navigation-replay.json").exists() else {}
    )
    rows = (
        ledger.get("results", {})
        if (folder / "discovery.json").exists()
        and ledger.get("discovery_sha256") == sha(folder / "discovery.json")
        else {}
    )
    counts = Counter(v["outcome"] for v in rows.values())
    index_file = folder / "maestro-flows" / "index.json"
    flow_index = read(index_file) if index_file.exists() else {}
    flows = (
        {r["route_id"]: r for r in flow_index.get("routes", [])}
        if (
            (folder / "discovery.json").exists()
            and flow_index.get("discovery_sha256") == sha(folder / "discovery.json")
        )
        else {}
    )
    scope = read(folder / "scope.json")
    lines = [
        "# Android 실기기 동선",
        "",
        f"기기 {scope['device_model']} · Maestro {db['maestro_version']} · 앱 {scope['app_id']}",
        "",
        f"관찰 경로 {len(db['routes'])}개 · 독립 재생 일치 {counts['MATCHED']}개 · 불일치 {counts['DIVERGED']}개 · 재생 미확인 {counts['UNVERIFIED']}개 · 미실행 {len(db['routes'])-len(rows)}개",
        "",
        f"관찰 화면 상태 {len(db['screens'])}개 · 탐색 시도 {db['examined']}개 · 전이를 입증하지 못한 시도 {len(db['failures'])}개 · 대기 후보 {len(db['pending'])}개",
        "",
        f"깊이 {db['depth'] if db['depth'] is not None else '무제한'} · "
        f"스크롤 {db['scroll_pages'] if db['scroll_pages'] is not None else '끝 또는 방문 위치까지'} · "
        f"탐색 상태 {db.get('traversal_status', '이전 버전')}",
        "",
        "[동선 트리 열기](route-tree.html)",
    ]
    if (folder / "features.md").exists():
        lines += ["", "[기능별 대표 동선](features.md) · [기능별 YAML 전달 묶음](features.zip)"]
    if scope.get("entry_labels"):
        lines += ["", "시작 메뉴 " + cell(" → ".join(scope["entry_labels"]))]
        lines += [
            "",
            "이 표는 시작 메뉴를 거쳐 도달한 경로다. 여러 메뉴가 공유하는 검색·도움말 등은 UI만으로 소속을 확정할 수 없다.",
        ]
    if flows:
        ready = sum(r["export"] == "READY" for r in flows.values())
        lines += [
            "",
            f"[Maestro 전달 묶음](maestro-flows.zip) · [경로별 YAML 목록](maestro-flows/index.json) · "
            f"입력 없이 실행 가능 {ready}개 · 화면 텍스트 보완 필요 {len(flows)-ready}개",
        ]
    if db.get("movement"):
        m = db["movement"]
        lines += [
            "",
            f"기기 조작 요청 {m['ui_requests']}회 · 앱 재시작 {m['app_restarts']}회 · "
            f"현재 위치에서 바로 시도 {m['in_place']}회 · 부모 복귀 확인 {m['confirmed_returns']}/{m['return_attempts']}회 · "
            f"시작 화면에서 경로 복구 {m['root_recoveries']}회.",
        ]
    if scope["profile"] == "public-ui":
        lines += [
            "",
            "일반 앱의 데이터를 유지하고 재시작했다. 운영 서버의 데이터 초기화 확인값은 제공되지 않는다.",
        ]
    lines += [
        "",
        "## 시작 조작별 경로",
        "",
        "| 시작 조작 | 관찰 경로 | 재생 일치 |",
        "| --- | ---: | ---: |",
    ]
    starts = Counter(p[0]["action"]["name"] for p in db["routes"].values())
    matched = Counter(
        p[0]["action"]["name"]
        for rid, p in db["routes"].items()
        if rows.get(rid, {}).get("outcome") == "MATCHED"
    )
    for name, count in starts.most_common():
        lines.append(f"| {cell(name)} | {count} | {matched[name]} |")
    lines += [
        "",
        "## 기능별 대표 동선" if "feature_names" in db else "## 전체 관찰 경로",
        "",
        "| 기능 | 대표 조작 순서 | 도착 화면 | 실기기 재생 | Maestro |",
        "| --- | --- | --- | --- | --- |",
    ]
    for i, (rid, path) in enumerate(db["routes"].items(), 1):
        row = rows.get(rid, {})
        desc = " → ".join(t["action"]["name"] for t in path)
        status = row.get("outcome", "미실행") + ((" · " + row["reason"]) if "reason" in row else "")
        f = flows.get(rid)
        link = f"[YAML](maestro-flows/{f['file']}) · {f['maestro_test']}" if f else "대기"
        name = db.get("feature_names", {}).get(rid, i)
        lines.append(
            f"| {cell(name)} | {cell(desc)} | {cell(path[-1]['to'])} | {cell(status)} | {link} |"
        )
    lines += ["", "## 남은 범위", ""]
    for name, count in Counter(v["reason"].split(":")[0] for v in db["failures"].values()).most_common():
        lines.append(f"- {cell(name)} · {count}건")
    for screen, reason in sorted(db["limits_seen"].items()):
        lines.append(f"- {cell(screen)} · {cell(reason)}")
    excluded = Counter(
        v["reason"] for screen in db["screens"].values() for v in screen.get("unhandled", {}).values()
    )
    if excluded:
        lines += [
            "",
            "## 시도에서 제외한 조작",
            "",
            "같은 컨트롤이 서로 다른 화면에서 보이면 각각 센다.",
            "",
            "| 제외 사유 | 화면과 컨트롤의 조합 수 |",
            "| --- | ---: |",
        ]
        for reason, count in excluded.most_common():
            lines.append(f"| {cell(reason)} | {count} |")
    lines += [
        "",
        "화면별 미분류 조작, 반복 콘텐츠 및 대기 후보는 exploration.json에 기록했다. 결제·충전·게시·팔로우·계정 변경은 자동 탐색 경계다.",
    ]
    (folder / "routes.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    render_tree(folder, db, rows, scope["app_id"], flows)
    print(lines[4])


def main():
    parser = argparse.ArgumentParser(description="Android 앱의 접근성 UI에서 동선을 발굴하고 독립 재생")
    cmd = parser.add_subparsers(dest="cmd", required=True)
    for name in (
        "discover",
        "replay",
        "report",
        "export-flows",
        "hydrate-flows",
        "verify-flow",
        "feature-pack",
        "exercise-comments",
    ):
        p = cmd.add_parser(name)
        p.add_argument("--out", type=Path, required=True)
        if name == "export-flows":
            p.add_argument("--check-syntax", action="store_true")
        if name not in ("report", "export-flows", "feature-pack"):
            p.add_argument("--serial")
        if name not in ("report", "export-flows", "feature-pack"):
            p.add_argument("--reset-provider", type=Path, help="통제된 QA 환경용 초기화 실행 파일")
        if name == "discover":
            p.add_argument("--app", required=True, help="설치된 Android 앱의 패키지명")
            p.add_argument(
                "--menu",
                action="append",
                default=[],
                help="시작 메뉴의 접근성 레이블 또는 ID. 하위 메뉴는 순서대로 반복",
            )
            p.add_argument(
                "--max-actions",
                type=int,
                help="이번 호출의 시도 수. 기본은 대기열 소진까지",
            )
            p.add_argument("--depth", type=int, help="명시한 경우에만 경로 깊이 제한")
            p.add_argument("--scroll-pages", type=int, help="명시한 경우 같은 목록의 스크롤 횟수 제한")
            p.add_argument(
                "--scroll-plateau",
                type=int,
                help="무한 피드 표본화 시 새 조작 없이 연속 진행할 페이지 수",
            )
            p.add_argument("--resume", action="store_true")
            p.add_argument(
                "--qa-actions",
                action="store_true",
                help="QA용 버튼·스위치·작성 및 편집 화면 탐색. 삭제·탈퇴·로그아웃은 항상 제외",
            )
            p.add_argument(
                "--deepen",
                action="append",
                default=[],
                metavar="FEATURE",
                help="저장된 기능 ID 또는 이름의 도착 화면을 재확인하고 하위 조작 탐색",
            )
            p.add_argument(
                "--via",
                action="append",
                default=[],
                metavar="LABEL",
                help="현재 UI에서 보이는 메뉴나 작품명을 순서대로 지나 도착 화면의 기능 탐색",
            )
            p.add_argument("--fixture", type=Path, help="통제된 QA 환경의 초기 데이터 JSON")
        if name in ("replay", "hydrate-flows"):
            p.add_argument("--limit", type=int)
        if name == "replay":
            p.add_argument("--route", action="append", default=[], help="이 대표 경로만 새로 독립 재생")
        if name == "verify-flow":
            p.add_argument("--route", action="append", required=True, help="검증할 route_id. 반복 가능")
        if name == "exercise-comments":
            p.add_argument(
                "--controls", type=Path, required=True, help="QA 앱의 댓글 편집기·행·버튼 바인딩 JSON"
            )
            p.add_argument("--case-id", required=True, help="작성과 수정을 한 번만 실행할 케이스 이름")
    args = parser.parse_args()
    if args.cmd == "discover" and args.deepen and not args.resume:
        parser.error("--deepen은 기존 실행의 --resume과 함께 사용하세요")
    if args.cmd == "discover" and any(
        value is not None and value < 0 for value in (args.depth, args.scroll_pages, args.max_actions)
    ):
        parser.error("탐색 한도에는 0 이상의 수를 지정하세요")
    if args.cmd == "discover" and args.scroll_plateau is not None and args.scroll_plateau < 1:
        parser.error("--scroll-plateau에는 1 이상의 수를 지정하세요")
    if args.cmd == "report":
        report(args.out)
        return
    if args.cmd == "feature-pack":
        manifest = package(args.out)
        print(f"{len(manifest['features'])} UI features · {args.out/'features.zip'}")
        return
    if args.cmd == "export-flows":
        index = check_syntax(args.out) if args.check_syntax else publish(args.out)
        print(f"{len(index['routes'])} flows · {args.out/'maestro-flows'/'index.json'}")
        return
    serial = args.serial or adb("get-serialno")
    if args.cmd == "exercise-comments":
        from .comment_case import exercise

        with device_lease(serial):
            ok = exercise(args.out, serial, args.controls, args.case_id)
        if not ok:
            raise SystemExit(1)
        return
    if args.cmd == "verify-flow":
        with device_lease(serial):
            index = verify_flow(args.out, serial, args.route, args.reset_provider)
        failed = any(
            r["route_id"] in args.route and r["maestro_test"] != "CLI_PASSED" for r in index["routes"]
        ) or any(
            r["capability"] in args.route and r["maestro_test"] != "CLI_PASSED"
            for r in index.get("observations", [])
        )
        if failed:
            raise SystemExit(1)
        return
    with device_lease(serial), Maestro() as maestro:
        target = args.app if args.cmd == "discover" else read(args.out / "scope.json")["app_id"]
        device = Android(maestro, serial, target)
        if args.cmd == "discover":
            runner = Discovery(device, args.out, args.reset_provider)
            try:
                runner.discover(
                    args.max_actions,
                    args.depth,
                    args.scroll_pages,
                    args.resume,
                    args.fixture,
                    args.menu,
                    args.scroll_plateau,
                    args.deepen,
                    args.via,
                    args.qa_actions,
                )
            except (KeyboardInterrupt, ConnectionError):
                if runner.file.exists() and hasattr(runner, "db"):
                    runner.db = read(runner.file)
                    runner.db["traversal_status"] = "PAUSED"
                    write(runner.file, runner.db)
                    runner.snapshot()
                    report(args.out)
                raise
        elif args.cmd == "hydrate-flows":
            Replay(device, args.out, args.reset_provider).hydrate(args.limit)
            publish(args.out)
        else:
            Replay(device, args.out, args.reset_provider).replay(args.limit, args.route)
    if (args.out / "exploration.json").exists():
        report(args.out)


if __name__ == "__main__":
    main()
