"""Read-only recognition of comment navigation and explicit mutation controls."""

import re

LIST = re.compile(r"^(?:댓글(?:\s*(?:목록|보기))?|comments?|view comments|show comments)$", re.I)
OWN = re.compile(r"^(?:내(?:가 쓴)?\s*댓글|작성한 댓글|my comments|manage (?:my )?comments)$", re.I)
LIST_MARK = re.compile(
    r"^(?:댓글 목록 (?:닫기|새로고침)|댓글\s*[\d,]+개|comments\s*\([\d,]+\)|my comments|내 댓글)$", re.I
)
PROMPT = re.compile(
    r"^(?:(?:댓글|답글)(?:을|를)?\s*(?:남겨|입력|작성).{0,16}|(?:add|write|leave) a (?:comment|reply))\s*[.….!]*$",
    re.I,
)
MUTATIONS = {
    "comment.create": re.compile(
        r"^(?:(?:댓글|답글)\s*(?:쓰기|등록|작성)|작성 완료|등록|post comment|submit comment|add comment)$",
        re.I,
    ),
    "comment.edit": re.compile(
        r"^(?:(?:내\s*)?(?:댓글|답글)\s*)?(?:수정|편집)(?:하기)?$|^edit(?: comment| reply)?$", re.I
    ),
    "comment.delete": re.compile(
        r"^(?:(?:내\s*)?(?:댓글|답글)\s*)?삭제(?:하기)?$|^delete(?: comment| reply)?$", re.I
    ),
}
NAMES = {"comment.create": "댓글 작성", "comment.edit": "댓글 수정", "comment.delete": "댓글 삭제"}


def comment_screen(screen):
    if re.search("comment|reply", screen.activity, re.I) or any(
        re.search(r"(?:comment|reply)_(?:list|editor|composer|management)(?:_|$)", rid, re.I)
        for rid in screen.raw_ids
    ):
        return True
    visible = [n for n in screen.nodes if screen.visible(n)]
    if any(t == "내 댓글 정보" for n in visible for t in n.own) and any(
        "댓글" in n.labels for n in screen.selected
    ):
        return True
    return (
        any(t in ("댓글 목록 닫기", "댓글 목록 새로고침") for n in visible for t in n.own)
        or (
            any(LIST_MARK.fullmatch(t) for n in visible for t in n.own)
            and any(
                n.cls == "EditText" or any(OWN.fullmatch(t) for t in n.own) and n.selected
                for n in visible
            )
        )
        or any(
            re.fullmatch(
                r"(?:아직\s*)?(?:작성한|등록한|내가 쓴)\s*댓글이?\s*(?:없습니다|없어요)[.!]?", t
            )
            for n in visible
            for t in n.own
        )
    )


def navigation(label):
    if re.fullmatch(r"내 댓글 (?:옵션|더보기|메뉴)|(?:my|own) comment (?:options|menu)", label, re.I):
        return "comment_options"
    if OWN.fullmatch(label):
        return "own_comments"
    if LIST.fullmatch(label):
        return "comments"
    return None


def affordances(screen, own_menu=False):
    if not own_menu and not comment_screen(screen):
        return
    for n in screen.nodes:
        if not screen.visible(n):
            continue
        if n.cls == "EditText":
            prompt = next((t for t in n.labels if PROMPT.fullmatch(t)), None)
            if prompt:
                yield "comment.create", "EDITOR_VISIBLE", n, prompt
            elif re.fullmatch(r"(?:comment|reply)_(?:editor|input|composer|edit_text)", n.rid, re.I):
                yield "comment.create", "EDITOR_VISIBLE", n, ""
        if not n.clickable:
            continue
        # A comment body can itself contain the word "delete". Only accept an
        # isolated action label on an interactive control, never arbitrary row text.
        if n.cls not in ("Button", "ImageButton", "MenuItem") and not n.rid and len(set(n.labels)) != 1:
            continue
        if n.cls in ("TextView", "EditText") and not re.search("button|action|menu", n.rid, re.I):
            continue
        for name, pattern in MUTATIONS.items():
            label = next((t for t in n.own or n.labels if pattern.fullmatch(t)), None)
            if label:
                if name in ("comment.edit", "comment.delete") and not (
                    own_menu or re.search("댓글|답글|comment|reply", label + " " + n.rid, re.I)
                ):
                    continue
                yield name, "CONTROL_VISIBLE", n, label
