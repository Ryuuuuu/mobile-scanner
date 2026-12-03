"""App-independent accessibility observations, screen identity and candidate selection."""

import re
import unicodedata
from collections import Counter

from .android import short_id
from .action_policy import forbidden_control
from .sections import PREFIX, restricted_row, section_title, text_key
from .comments import navigation as comment_navigation, MUTATIONS, comment_screen


EFFECT = re.compile(
    r"buy|purchase|checkout|donate|subscribe|sign.?in|sign.?out|delete|remove|submit|publish|send|"
    r"install|download|share|follow|favorite|like_button|payment|toggle|permission|clear.data|\bsave\b|"
    r"구매|충전|결제|대여|적립|광고|로그인|로그아웃|탈퇴|삭제|편집|팔로우|차단|신고|공유|좋아요|"
    r"다운로드|저장하기|찜(?:하기|(?=\s|$))|댓글쓰기|댓글 쓰기|참여하기|인증|허용|전체 동의|구독|작성|보내기|"
    r"성인인증|18세|19세|청소년 이용불가|다시 보지 않기",
    re.I,
)
NAV = re.compile(
    r"(?:^|[_./-])(tab|nav|navigation|menu|drawer|toolbar|category|genre|filter|sort|"
    r"search|browse|detail|more|info|settings|section|open|shortcut)(?:$|[_./-])",
    re.I,
)
CONTENT = re.compile(r"(?:card|(?:list|grid)_?item|item_?(?:row|title)|title_?\d+|_\d{4,}$)", re.I)
LANDMARK = re.compile(
    r"toolbar|app_?bar|tab_?layout|navigation|drawer|view_?pager|horizontal_?pager|"
    r"title_?grid|recycler_?view|edit_?text|search_?input|dialog|sheet|list_?view",
    re.I,
)
HEADING = re.compile(
    r"toolbar.?title|action.?bar.?title|screen.?title|detail.?title|title.?name|header.?title", re.I
)
COMMON_NAV = re.compile(
    r"^(?:검색|설정|공지사항|메뉴|더보기|정렬|전체보기|전체 보기|도움말|고객센터|"
    r"자세히 보기|상세 보기|정보|홈|탐색|목록|뒤로|닫기|취소|search|settings|home|menu|"
    r"browse|details|help|more|about|back|close|cancel|filters?)$",
    re.I,
)
CLOSE = re.compile(r"^(닫기|close|dismiss)$", re.I)
ITEM_LABEL = re.compile(r"(?:^|,\s*)(?:작품명|상품명|도서명|item title|book title)\s+([^,]+)", re.I)
PRIVATE = re.compile(r"@|https?://|\d{3}[- ]?\d{3,4}[- ]?\d{4}|님|계정|account|profile[_ ]?name", re.I)


def normalized(value):
    return re.sub(r"\s+", " ", value.strip())


def template(value):
    return re.sub(r"\d{2,}", "#", value)


def label_for(node):
    # A Compose container can expose its accessible label on a child.
    return next(
        (
            normalized(v)
            for v in node.own + node.labels
            if v.strip() and v.strip() not in ("신규", "버튼")
        ),
        "",
    )


def title_tokens(values, *, allow_label_prefix=True):
    tokens = set()
    for raw in values:
        typed = ITEM_LABEL.search(raw) if allow_label_prefix else None
        if typed and 1 <= len(typed[1].strip()) <= 90 and not PRIVATE.search(typed[1]):
            tokens.add(text_key(typed[1]))
        for part in re.split(r"[\n,|]", raw):
            value = normalized(
                unicodedata.normalize("NFC", part).replace("\u200b", "").replace("\u00ad", "")
            )
            if not (3 <= len(value) <= 90) or PRIVATE.search(value) or COMMON_NAV.fullmatch(value):
                continue
            tokens.add(short_id(value))
            if allow_label_prefix and " " in value:
                suffix = value.split(" ", 1)[1]
                if len(suffix) >= 4:
                    tokens.add(short_id(suffix))
    return sorted(tokens)


def item_binding(node, action):
    """Match the explicit item title field, independently of ratings and read badges."""
    if action["kind"] != "work":
        return None
    if action.get("role") == "section":
        title = section_title(node)
        if not title or text_key(title) != action["label_key"]:
            return None
        for label in node.own:
            prefix = PREFIX.match(label)
            if prefix:
                pattern = (
                    r"^\s*"
                    + re.escape(prefix[0].strip())
                    + r"\s+"
                    + r"\s+".join(re.escape(word) for word in title.split())
                    + r"(?:\s*,[^\n]*|\s+(?:읽음|마지막\s+읽음|별점|평점|업데이트|read|rating|updated)(?=[\s,|]|$)[^\n]*)?\s*$"
                )
                if re.fullmatch(pattern, label):
                    return title, pattern
        return None
    if action.get("item_key"):
        for value in node.own:
            for part in value.split(","):
                title = part.strip()
                if text_key(title) == action["item_key"] and not PRIVATE.search(title):
                    return title, r"^\s*(?:[^,\n]+,\s*)*" + re.escape(title) + r"\s*(?:,[^\n]*)?$"
        return None
    for label in node.own:
        match = ITEM_LABEL.search(label)
        if match:
            title = match[1].strip()
            if text_key(title) in action.get("target_tokens", ()) and not PRIVATE.search(title):
                field = label[match.start() : match.start(1)].lstrip(", ").strip()
                return (
                    title,
                    r"^\s*(?:[^,\n]+,\s*)*"
                    + re.escape(field)
                    + r"\s+"
                    + re.escape(title)
                    + r"\s*(?:,[^\n]*)?$",
                )
    return None


class Screen:
    def __init__(self, activity, nodes, width, height, *, functional=False, qa_actions=False):
        self.functional = functional
        self.qa_actions = qa_actions
        self.activity = activity.rsplit(".", 1)[-1]
        self.nodes, self.width, self.height = nodes, width, height
        self.raw_ids = Counter(n.rid for n in nodes if n.rid)
        self.clicks = [n for n in nodes if n.clickable and self.visible(n)]
        self.selected = [n for n in nodes if n.selected and self.visible(n) and label_for(n)]
        self.nav_ref = {id(n): self.nav_group(n) for n in self.clicks + self.selected}
        selected = sorted(
            {
                self.anchor_label(n)
                for n in self.selected
                if len(n.labels) <= 4 and (self.nav_ref[id(n)] or n.rid or n.own)
            }
        )
        landmarks = sorted({template(n.rid) for n in nodes if n.rid and LANDMARK.search(n.rid)})
        headings = sorted(
            {short_id(label_for(n)) for n in nodes if label_for(n) and self.heading_node(n)}
        )
        controls = sorted(
            {
                normalized(v)
                for n in self.clicks
                for v in n.own + n.labels[:1]
                if COMMON_NAV.fullmatch(normalized(v))
            }
        )
        # Rich structural anchors remain stable when a feed recycles its rows.
        shape = sorted(
            {
                (template(n.rid), n.cls)
                for n in nodes
                if n.rid
                and not n.clickable
                and not re.search(
                    "ad_|banner|tooltip|image|badge|recommend|loading|thumbnail", n.rid, re.I
                )
            }
        )
        overlays = sorted(
            {n.rid for n in nodes if re.search(r"(?:^|_)(?:sheet|dialog|modal)(?:_|$)", n.rid, re.I)}
        )
        # A selected navigation state must survive attachment of feed ads and lazy lists.
        if selected:
            signature = [self.activity, selected, overlays]
        elif headings:
            signature = [self.activity, headings, overlays]
        else:
            signature = [self.activity, landmarks, controls, shape[:24], overlays]
        self.items, self.omitted, self.unhandled = self.controls()
        if functional:
            # Expanded panels can keep the same heading and selected tab. Static menu
            # controls distinguish those states without hashing the titles in a feed.
            signature.append(
                sorted(
                    {
                        template(a.get("id") or a["name"])
                        for a, _ in self.items.values()
                        if a["kind"] in ("menu", "dismiss")
                        and (a.get("id") or COMMON_NAV.fullmatch(a["name"]))
                    }
                )
            )
        self.key = (
            self.activity
            + " / "
            + (" · ".join(selected) if selected else "화면")
            + " #"
            + short_id(signature)[:10]
        )
        self.area = self.activity
        self.identifiable = bool(
            selected or headings or self.clicks and (landmarks or controls or len(shape) >= 3)
        )
        # Include visible text-only rows so two pages without clickable cards can still differ.
        self.scroll_position = (
            short_id(
                [
                    (n.rid, n.own, n.bounds[1] // 8, n.bounds[3] // 8)
                    for n in nodes
                    if n.inside_scroll and self.visible(n) and (n.own or n.clickable)
                ]
            )
            if any(n.inside_scroll and n.own for n in nodes)
            else None
        )
        self.viewport = short_id(
            [
                (template(n.rid), short_id(label_for(n)), n.bounds[1] // 48)
                for n in self.clicks
                if height * 0.11 < n.bounds[1] < height * 0.86
                and label_for(n)
                and not EFFECT.search(n.rid)
            ]
        )
        self.dismiss = next(
            (
                a
                for a, ns in self.items.values()
                if a["kind"] == "dismiss"
                and len(ns) == 1
                and not self.selected
                and len(self.clicks) <= 8
            ),
            None,
        )

    def visible(self, n):
        x, y, r, b = n.bounds
        return min(r, self.width) - max(x, 0) >= 5 and min(b, self.height) - max(y, 0) >= 5

    def heading_node(self, n):
        return bool(
            n.own
            and (
                n.heading
                or HEADING.search(n.rid)
                or n.rid in ("title", "name")
                and (
                    n.bounds[1] < self.height * 0.35 or any("toolbar" in a.lower() for a in n.ancestors)
                )
            )
        )

    def nav_group(self, n):
        label = label_for(n)
        if self.functional and ITEM_LABEL.search(label):
            return ""
        if not label or len(label) > 35:
            return ""
        ids = "/".join(n.ancestors + (n.rid,)).lower()
        x, y, r, b = n.bounds
        bar_peers = {
            m.bounds[0]
            for m in self.clicks
            if not m.inside_scroll and abs(m.bounds[1] - y) < 12 and abs(m.bounds[3] - b) < 12
        }
        if y > self.height * 0.84 and (
            re.search("bottom.*nav|navigation.?bar", ids)
            or (
                not n.inside_scroll
                and b - y < self.height * 0.1
                and len(bar_peers) >= 3
                and any(
                    not p.inside_scroll and y - 8 <= p.bounds[1] <= b and p.bounds[3] <= b + 8
                    for p in self.selected
                )
            )
        ):
            return "bottom"
        if re.search(r"(?:^|[_/])tab(?:$|[_/])|tablayout|tabstrip", ids):
            return "tabs:" + template(n.rid.rsplit("_", 1)[0]) if n.rid else "tabs"
        if n.bounds[3] - n.bounds[1] > self.height * 0.10:
            return ""
        for peer in self.selected:
            if (
                abs(peer.bounds[1] - n.bounds[1]) < 12
                and abs(peer.bounds[3] - n.bounds[3]) < 12
                and peer.bounds != n.bounds
            ):
                return "peers"
        return ""

    @staticmethod
    def anchor_label(n):
        label = label_for(n)
        if PRIVATE.search(label) or len(label) > 35:
            return template(n.rid) or "선택-" + short_id(label)[:8]
        return re.sub(r"\s+\d+$", "", label)

    def controls(self):
        items, omitted, unhandled = {}, Counter(), {}
        comments = self.functional and comment_screen(self)

        def skip(n, reason):
            omitted[reason] += 1
            token = (
                n.rid
                if n.rid and not PRIVATE.search(n.rid)
                else "control-" + short_id([n.ancestors[-2:], label_for(n)])
            )
            unhandled[token + reason] = {"selector_id": token, "reason": reason}

        def add(action, n):
            key = action["kind"] + ":" + action["name"] + ":" + short_id(action)[:8]
            bucket = items.setdefault(key, (action, []))[1]
            if all(p.bounds != n.bounds for p in bucket):
                bucket.append(n)

        toggles = [t for t in self.nodes if t.toggle]
        for n in self.clicks:
            if forbidden_control(self, n):
                skip(n, "사용자 제외 · 삭제·지우기·탈퇴·로그아웃")
                continue
            if n.selected or (
                len(n.labels) <= 4
                and any(
                    s.bounds[0] >= n.bounds[0]
                    and s.bounds[1] >= n.bounds[1]
                    and s.bounds[2] <= n.bounds[2]
                    and s.bounds[3] <= n.bounds[3]
                    for s in self.selected
                )
            ):
                continue
            label = label_for(n)
            if self.functional and re.fullmatch(
                r"이전화|다음화|(?:next|previous) (?:chapter|episode)", label, re.I
            ):
                skip(n, "다른 회차의 이용 조건 미확인")
                continue
            if (
                comments
                and n.cls == "EditText"
                or any(p.fullmatch(t) for p in MUTATIONS.values() for t in n.labels)
            ):
                if (
                    self.qa_actions
                    and n.cls != "EditText"
                    and any(
                        re.fullmatch(
                            r"(?:댓글|답글)\s*(?:쓰기|작성)|write (?:a )?comment|edit comment|댓글 수정",
                            t,
                            re.I,
                        )
                        for t in n.own
                    )
                ):
                    add(
                        {
                            "kind": "menu",
                            "name": label,
                            "id": n.rid,
                            "group": "",
                            "label_key": short_id(label),
                        },
                        n,
                    )
                    continue
                skip(n, "댓글 작성·수정·삭제 관찰 지점")
                continue
            unit = section_title(n) if self.functional else None
            if unit and (restricted_row(n) or any(EFFECT.search(v) for v in (*n.child_ids, *n.labels))):
                skip(n, "이용 조건이 있는 콘텐츠")
                continue
            if not self.qa_actions and (
                n.toggle
                or any(
                    t.bounds[0] >= n.bounds[0]
                    and t.bounds[1] >= n.bounds[1]
                    and t.bounds[2] <= n.bounds[2]
                    and t.bounds[3] <= n.bounds[3]
                    for t in toggles
                )
            ):
                skip(n, "설정 변경")
                continue
            if not self.qa_actions and (
                EFFECT.search(n.rid + " " + " ".join(n.labels[:4]))
                or re.search(r"(?:^|_)ad(?:_|$)", n.rid, re.I)
            ):
                skip(n, "계정·거래·외부 동작")
                continue
            if PRIVATE.search(label):
                skip(n, "개인 식별 화면")
                continue
            group = self.nav_ref[id(n)]
            comment_role = comment_navigation(label) if self.functional else None
            if comment_role:
                if comment_role == "comments" and any(
                    self.anchor_label(peer).casefold()
                    in {"my", "profile", "my profile", "내 활동", "내 프로필"}
                    for peer in self.selected
                ):
                    comment_role = "own_comments"
                add(
                    {
                        "kind": "menu",
                        "role": comment_role,
                        "name": label,
                        "id": n.rid,
                        "group": group,
                        "label_key": short_id(label),
                    },
                    n,
                )
                continue
            content = CONTENT.search(n.rid) or n.rid and self.raw_ids[n.rid] > 1 and label and not group
            menu = (
                COMMON_NAV.fullmatch(label)
                or n.disclosure
                or NAV.search("/".join(n.ancestors[-2:] + (n.rid,)))
                or bool(re.search(r"chevron|navigate.next|disclosure", " ".join(n.labels), re.I))
            )
            if unit and not PRIVATE.search(unit) and len(unit) <= 90:
                add(
                    {
                        "kind": "work",
                        "role": "section",
                        "name": "회차·챕터 열람",
                        "id": n.rid,
                        "group": "",
                        "label_key": text_key(unit),
                        "target_tokens": [text_key(unit)],
                    },
                    n,
                )
                continue
            if CLOSE.fullmatch(label) and (not n.rid or re.search("close|dismiss|cancel", n.rid, re.I)):
                kind = "dismiss"
            elif group == "peers":
                kind = "filter"
            elif group:
                kind = "tab"
            elif content or (self.functional and ITEM_LABEL.search(label)):
                if comments:
                    skip(n, "댓글 본문 또는 반복 행")
                    continue
                kind = "work"
            elif menu and (n.rid or label):
                kind = "menu"
            elif self.qa_actions and label and (n.toggle or n.cls in ("Button", "ImageButton")):
                kind = "menu"
            else:
                skip(n, "분류되지 않은 화면 조작")
                continue
            if kind == "work" and (not label or not title_tokens(n.labels)):
                skip(n, "내용 식별 근거 부족")
                continue
            display = (
                self.anchor_label(n)
                if group or COMMON_NAV.fullmatch(label) or self.qa_actions and kind == "menu"
                else "콘텐츠 상세" if kind == "work" else (n.rid or "메뉴-" + short_id(label)[:8])
            )
            action = {"kind": kind, "name": display or n.rid, "id": n.rid, "group": group}
            if label:
                action["label_key"] = short_id(label)
            if kind == "work":
                action["target_tokens"] = title_tokens(n.labels)
            add(action, n)
        containers = [
            n
            for n in self.nodes
            if n.scroll
            and self.visible(n)
            and n.bounds[3] - n.bounds[1] > self.height * 0.3
            and n.bounds[2] - n.bounds[0] > self.width * 0.5
        ]
        if containers:
            node = min(
                containers,
                key=lambda n: (
                    not bool(n.rid),
                    (n.bounds[2] - n.bounds[0]) * (n.bounds[3] - n.bounds[1]),
                ),
            )
            add({"kind": "scroll", "name": "아래로 스크롤", "id": node.rid}, node)
        return items, dict(omitted), unhandled

    def resolve(self, action):
        exact = next((ns[0] for a, ns in self.items.values() if a == action and len(ns) == 1), None)
        if exact:
            return exact
        if action["kind"] == "work" and action.get("role") != "section":
            matches = [
                n
                for a, ns in self.items.values()
                if a["kind"] == "work"
                and a.get("id") == action.get("id")
                and a.get("group") == action.get("group")
                for n in ns
                if item_binding(n, action)
            ]
            return matches[0] if len(matches) == 1 else None
        if action.get("role") not in ("comments", "own_comments", "comment_options"):
            return None
        matches = [
            n
            for a, ns in self.items.values()
            if all(a.get(k) == action.get(k) for k in ("role", "kind", "id", "label_key"))
            for n in ns
        ]
        return matches[0] if len(matches) == 1 else None

    def confirms_content(self, tokens):
        values = [
            v
            for n in self.nodes
            if self.heading_node(n)
            or (n.own and not n.clickable and n.bounds[1] < self.height * 0.32 and not n.scroll)
            for v in n.own
        ]
        return bool(set(tokens) & set(title_tokens(values, allow_label_prefix=False)))
