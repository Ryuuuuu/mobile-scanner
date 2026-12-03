"""User-excluded operations and destructive confirmation dialogs."""

import re
import unicodedata


EXCLUDED = re.compile(
    r"삭제|지우(?:기|개|세요|시겠|겠습)|지웁|지울(?:까|래)|지워(?:요|질|짐)|"
    r"비우(?:기|세요|시겠|겠습)|비웁|비울(?:까|래)|탈퇴|로그\s*아웃|로그오프|"
    r"(?:데이터|기록|계정|캐시|저장소|설정|목록)\s*(?:초기화|제거|정리)|"
    r"초기화|휴지통으로|휴지통\s*비우|지움|목록에서\s*제거|앱\s*제거|연결\s*해제|"
    r"계정\s*(?:해지|닫기|폐쇄|비활성화)|영구\s*제거|"
    r"\b(?:delet(?:e|ion|ing)|remov(?:e|al)|erase|wipe|trash|discard|purge|reset|unlink|uninstall|"
    r"logout|logoff|(?:log|sign)\s*(?:out|off)|withdraw(?:al)?|deactivat(?:e|ion))\b|"
    r"\b(?:clear|empty)\s+(?:all|history|cache|data|storage|list|trash|records|downloads)\b|"
    r"\b(?:close|terminate|leave)\s+(?:(?:my|the|your)\s+)?(?:account|membership)\b",
    re.I,
)
CONFIRM = re.compile(r"^(?:확인|예|네|계속|완료|동의|ok|yes|confirm|continue|proceed|done)$", re.I)


def excluded(value):
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"([a-z])([A-Z])", r"\1 \2", value).replace("_", " ").replace("-", " ")
    return bool(
        EXCLUDED.search(value)
        or re.fullmatch(
            r"(?:(?:btn|button|action)\s+)?(?:clear|empty|지우기|비우기)(?:\s+(?:button|btn))?",
            value,
            re.I,
        )
    )


def forbidden_control(screen, node):
    if any(excluded(v) for v in (node.rid, *node.labels, *node.child_ids)):
        return True
    if not (
        any(CONFIRM.fullmatch(t.strip()) for t in node.labels)
        or re.search(r"confirm|positive|button1", node.rid, re.I)
    ):
        return False
    # Android dialogs can be anonymous Compose containers. A neutral confirmation
    # next to destructive instructions must also stop before dispatch.
    return any(screen.visible(n) and any(excluded(t) for t in (n.rid, *n.own)) for n in screen.nodes)
