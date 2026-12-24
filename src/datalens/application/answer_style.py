"""답변 스타일 — graphio 질의의 `[답변 형식]` 구역만 바꿔 끼운다 (2026-11-04).

graphio 는 AI 질의 지시 안에서 형식·길이 규칙(규칙 8)을 `[답변 형식]`…`[/답변 형식]` 으로 감싸
보낸다(graphio `rca/llm.py` `_answer_format`). 구역 밖(증거 규칙)은 graphio 검증기와 짝이라
건드리지 않는다 — 여기서 고르는 것은 형식과 길이뿐이다.

* DataLens 에는 system 역할이 없어 graphio 가 지시와 질문을 **사용자 메시지 하나**로 합쳐 보낸다.
  그래서 바꿔 끼우는 자리는 이번 메시지 본문이다.
* **RCA 응답의 답변 형식은 여기 값이 정본이다**(2026-11-04 사용자 "꺼짐인데 실제로는 들어가 있다").
  예전의 `enabled`(바꿔 끼울지) 스위치는 없앴다 — "꺼짐"이 "형식 없음"이 아니라 "graphio 기본값
  그대로"라는 뜻이라 화면과 실제가 다르게 읽혔다. graphio 의 구역은 DataLens 없이 모델에 바로 붙을 때만
  쓰이는 비상값이다.
* **2026-12-14 기본값을 바꿨다 — 6~15문장 고정 틀 → 2~10문장 질문 맞춤 + 어순·말투 지침(`guide`).**
  lab 실측(gemma4:12b, ko·ja 증거팩 질문 7종 × 변형 5종): 고정 틀은 "왜 끊겨?"에도 결론·근거·영향·조치를
  다 쓴 14문장 보고서를 냈다. 질문 맞춤 문구만으로 길이가 40~50% 줄었고(graphio 검증기가 버린 줄 증가 없음),
  일본어는 ビジネス日本語 지침과 직역투 바꿔 쓰기 예시를 줄 때 「〜となっております」「ご確認ください」로
  옮겨 갔다. **ja 요청이면 구역 문구 자체를 일본어로 쓴다** — 한국어 지시가 답에 직역투·한글로 새어 나왔다.
* **2026-12-25 풀어 쓰는 설명(`explain`)을 기본으로 켰다(ADR-043).** 사용자 "딱딱하고 앵무새처럼 반복만 한다" —
  위 12-14 의 "묻지 않은 것은 한 문장만"이 준비된 질문에서도 화면 카드 문구를 옮겨 적는 답을 만들었다. 끄면
  12-14 문구 그대로다(문장 수도 2~10 으로 되돌리려면 설정 화면에서 함께 바꾼다).
* 표지가 한 쌍이 아니면 **아무것도 바꾸지 않는다.** 이어 묻기는 질문만 보내므로 표지가 없고,
  첫 질문의 형식을 따라간다.
* 표지 문자열은 graphio `ANSWER_FORMAT_OPEN/CLOSE` 와 같아야 한다. 저쪽을 바꾸면 여기도 바꾼다.
"""

from __future__ import annotations

import re
from typing import Any

OPEN, CLOSE = "[답변 형식]", "[/답변 형식]"

DEFAULTS: dict[str, Any] = {
    "min_sentences": 2,
    "max_sentences": 16,
    "max_chars": None,
    "markdown": True,
    # 어순(첫 문장에 직답)·말투(ko 합쇼체 / ja ビジネス日本語) 지침을 구역에 넣는다
    "guide": True,
    # 결론·원인·영향을 묻는 질문에 운영자가 이해하도록 풀어 쓴다(ADR-043). 끄면 12-14 어순(직답 + 필요한 것만)
    "explain": True,
    "extra": "",
}

RETIRED = frozenset({"enabled"})

# 2026-12-14 이전 기본값. runtime.json 은 화면에서 저장하지 않아도 전체 값을 스냅샷으로 남기므로, 저장된 값이
# 이것과 똑같으면 사용자가 고른 값이 아니라 옛 기본값으로 보고 새 기본값으로 올린다(`upgrade_stored`).
LEGACY_DEFAULTS: tuple[dict[str, Any], ...] = (
    {"min_sentences": 6, "max_sentences": 15, "max_chars": None, "markdown": True, "extra": ""},
    # 2026-12-14 ~ 12-25
    {"min_sentences": 2, "max_sentences": 10, "max_chars": None, "markdown": True, "guide": True, "extra": ""},
)


def upgrade_stored(values: dict[str, Any]) -> dict[str, Any]:
    """저장된 값이 옛 기본값 그대로면 새 기본값을, 아니면 그대로 돌려준다(검사는 `check` 가 한다)."""
    kept = {k: v for k, v in values.items() if k not in RETIRED}
    return dict(DEFAULTS) if kept in LEGACY_DEFAULTS else values


class AnswerStyleError(ValueError):
    pass


def check(values: dict[str, Any]) -> dict[str, Any]:
    """부분 갱신 값을 검사해 전체 설정으로 돌려준다(빠진 항목은 기본값)."""
    # 없앤 스위치 — runtime.json 에 남았거나 옛 화면이 보내도 거부하지 않고 버린다
    values = {k: v for k, v in values.items() if k not in RETIRED}
    unknown = set(values) - set(DEFAULTS)
    if unknown:
        raise AnswerStyleError(f"unknown answer_style field: {sorted(unknown)[0]}")
    style = {**DEFAULTS, **values}
    if not isinstance(style["markdown"], bool):
        raise AnswerStyleError("markdown must be boolean")
    if not isinstance(style["guide"], bool):
        raise AnswerStyleError("guide must be boolean")
    if not isinstance(style["explain"], bool):
        raise AnswerStyleError("explain must be boolean")
    lo, hi = style["min_sentences"], style["max_sentences"]
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (lo, hi)) or not 1 <= lo <= hi <= 50:
        raise AnswerStyleError("sentences must satisfy 1 <= min <= max <= 50")
    cap = style["max_chars"]
    if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or not 100 <= cap <= 10000):
        raise AnswerStyleError("max_chars must be empty or 100..10000")
    extra = style["extra"]
    if not isinstance(extra, str) or len(extra) > 300 or "\n" in extra:
        raise AnswerStyleError("extra must be one line of at most 300 chars")
    # 추가 지시가 표지를 담으면 다음 요청에서 구역이 둘로 보인다
    if OPEN in extra or CLOSE in extra:
        raise AnswerStyleError("extra must not contain the format markers")
    style["extra"] = extra.strip()
    return style


_KANA = re.compile(r"[ぁ-んァ-ヶ]")


def _lang(message: str, zone: str = "") -> str:
    # graphio 는 ja 요청이면 규칙 5 를 "**일본어**로" 로 바꾼다. 2026-12-14 부터는 지시문 전체가 일본어라 그 문구가 없다 —
    # 구역 자체가 일본어(가나)인지로 본다. 증거에는 한국어 답에도 일본 지명이 있어 메시지 전체로는 가리지 않는다
    return "ja" if "**일본어**로" in message or _KANA.search(zone) else "ko"


_TEXT: dict[str, dict[str, str]] = {
    "ko": {
        "length": "8. 답은 {lo}~{hi}문장 범위에서 질문에 맞는 길이로 쓴다. 짧은 구어 질문(예: '왜 끊겨?')에는 범위의 짧은 쪽으로 "
                  "핵심만, 설명·정리를 요청한 질문에는 필요한 만큼 쓴다.",
        "order": "   어순: ① 첫 문장에서 질문에 바로 답한다(결론 + 가장 결정적인 근거 하나). ② 이어서 판단 근거. "
                 "③ 묻지 않은 영향·조치·과거 비교는 꼭 필요한 것만 한 문장으로 덧붙인다.",
        "explain_length": "8. 답은 {lo}~{hi}문장 범위에서 질문에 맞는 길이로 쓴다. 값 하나나 예·아니요를 묻는 질문에는 짧게 답한다. "
                          "결론·원인·근거·영향을 묻거나 설명을 요청한 질문에는 이 장애를 처음 보는 운영자도 이해하도록 충분히 풀어 쓴다.",
        "explain": "   설명하는 답은 다음 흐름을 문단으로 이어 쓴다. 이 흐름은 '묻지 않은 것은 필요할 때만 쓴다'는 규칙보다 앞선다. "
                   "항목 이름이나 번호는 답에 적지 않고, 자료에 없는 항목은 건너뛴다.\n"
                   "   - 결론 한 문장.\n"
                   "   - 무슨 일인지: 사용자가 겪는 증상, 그리고 문제가 된 구간·지표·신호가 원래 어떤 일을 하는지 쉬운 말로. "
                   "지표는 무엇을 재는 값이고 나빠지면 사용자가 무엇을 느끼는지까지 말한다.\n"
                   "   - 평소와 비교: 크게 달라진 것을 먼저, 그대로인 것은 한두 개만, 모두 평소 값과 지금 값에 근거 ID 를 붙여 든다. "
                   "자료에서 두 값을 찾지 못한 지표는 평소와 비슷하다고도 정상이라고도 쓰지 않는다.\n"
                   "   - 그래서 어떤 상황인지(비교 바로 뒤에 한두 문장으로 꼭 쓴다): 바로 위에 값으로 든 것만 합쳐, 사용자의 통신에서 "
                   "어느 단계가 나빠졌고 어느 단계는 그대로인지 말한다. 위에 들지 않은 현상(손실·끊김·혼잡 등)을 보태지 않는다. 이용자는 불편을 겪었는데 망에서 잰 평균값은 그대로이면, "
                   "'평균값은 여러 이용자를 합친 값이라 일부 이용자의 불편이 드러나지 않을 수 있습니다'처럼 가능성으로만 덧붙인다. "
                   "나빠진 단계를 말할 뿐, 그것을 원인이나 의심되는 원인이라고 하지 않는다.\n"
                   "   - 왜 그렇게 보는지: 근거들이 어떻게 맞물려 결론이 되는지. 확정하지 못했으면 무엇이 모자라고, "
                   "그것이 왜 판단을 막는지. 조건식을 옮기지 말고 말로 풀어 쓴다.\n"
                   "   - 다음에 확인할 것: 무엇을 보면 되고, 그 결과에 따라 판단이 어떻게 갈리는지.",
        "explain_rule": "   이유를 말하는 문장은 '때문입니다'로 끝내지 말고 '~로 보입니다', '~라고 판단됩니다'로 쓴다.\n"
                        "   자료의 문구나 숫자 목록을 그대로 옮겨 적지 않는다. 숫자를 쓰면 그것이 운영자에게 무슨 뜻인지 함께 말하고, "
                        "장비·지역이 많으면 대표 몇 개와 전체 개수만 쓴다. 건수와 비율은 무엇을 센 것인지(전체인지 그 일부인지) 밝힌다.\n"
                        "   이 장애의 숫자·시각·장비·지역·원인은 자료에 있는 것만 쓴다. 통신 용어와 구간의 역할은 자료에 없어도 일반 지식으로 "
                        "설명한다. 그 문장은 '일반적으로 ~하는 구간입니다'처럼 써서 이 장애에서 관측한 사실과 구분하고, 숫자와 근거 ID 를 "
                        "붙이지 않는다. 뜻이 확실하지 않은 용어는 설명하지 않는다. 뜻풀이만 늘어놓지 말고 값을 말하는 문장 안에 짧게 넣는다.",
        "tone": "   말투: 운영자에게 업무 보고하듯 '~입니다', '~로 판단됩니다', '~을 확인해 주십시오'의 합쇼체로 통일한다. "
                "반말·해요체를 섞지 않는다. 증거 문장을 그대로 옮겨 적지 말고 풀어 쓴다. 번역투('~하는 것으로 보여집니다', "
                "'~에 있어서', '~되어지다')를 쓰지 않고, 접속어(그래서·다만·한편)로 문장을 잇는다.",
        "md": "   목록·굵게는 항목이 셋 이상 나란히 있을 때만 쓴다. 제목은 쓰지 않는다. HTML 과 링크는 쓰지 않는다.",
        "plain": "   평문 문단으로 쓴다. 마크다운 기호(#, -, *, |, `)와 HTML·링크는 쓰지 않는다. 문단은 줄바꿈으로 나누고 "
                 "문장마다 근거 증거 ID 를 괄호로 붙인다.",
        "cap": "   답 전체는 {n}자를 넘기지 않는다.",
    },
    "ja": {
        "length": "8. 回答は{lo}〜{hi}文の範囲で、質問に合った長さにする。短い口語の質問(例:「なぜ切れる？」)には範囲の短い側で"
                  "要点だけ、説明・整理を求める質問には必要なだけ書く。",
        "order": "   語順: ① 最初の一文で質問に直接答える(結論＋最も決定的な根拠1つ)。② 続けて判断の根拠。"
                 "③ 聞かれていない影響・対応・過去比較は、必要なものだけ一文で添える。",
        "explain_length": "8. 回答は{lo}〜{hi}文の範囲で、質問に合った長さにする。値一つや、はい・いいえを尋ねる質問には短く答える。"
                          "結論・原因・根拠・影響を尋ねる質問や説明を求める質問には、この障害を初めて見る運用担当者にも分かるように"
                          "十分にかみ砕いて書く。",
        "explain": "   説明する回答は、次の流れを段落でつなげて書く。この流れは「聞かれていないことは必要なときだけ書く」という"
                   "ルールより優先する。項目名や番号は回答に書かず、資料にない項目は飛ばす。\n"
                   "   - 結論を一文で。\n"
                   "   - 何が起きているか: 利用者に起きている症状と、問題となった区間・指標・信号が本来どのような役割を持つかを平易な言葉で。"
                   "指標は、何を測る値で、悪化すると利用者が何を感じるかまで述べる。\n"
                   "   - 平常時との比較: 大きく変わったものを先に、変わらないものは一、二個だけ、いずれも平常時と現在の値に根拠IDを付けて挙げる。"
                   "資料で二つの値が見つからない指標は、平常時と同程度とも正常とも書かない。\n"
                   "   - つまりどのような状況か(比較の直後に一、二文で必ず書く): すぐ上で値を挙げたものだけを合わせ、利用者の通信の"
                   "どの段階が悪化し、どの段階は変わらないかを述べる。上で挙げていない現象(損失・切断・混雑など)を付け加えない。利用者は不便を感じたのに網で測った平均値が変わらないなら、"
                   "「平均値は多くの利用者を合わせた値のため、一部の利用者の不便が表れないことがあります」のように可能性としてだけ添える。"
                   "悪化した段階を述べるだけで、それを原因とも、疑われる要因とも書かない。\n"
                   "   - そう判断する理由: 根拠同士がどうつながって結論になるか。確定できていなければ、何が足りず、"
                   "それがなぜ判断を妨げるのか。条件式を書き写さず、言葉で説明する。\n"
                   "   - 次に確認すること: 何を見ればよく、その結果によって判断がどう分かれるか。",
        "explain_rule": "   理由を述べる文は「〜のためです」で終えず、「〜と見られます」「〜と考えられます」と書く。\n"
                        "   資料の文言や数値の一覧をそのまま書き写さない。数値を書くときは、それが運用担当者にとって何を意味するかを併せて述べ、"
                        "装置・地域が多い場合は代表的なものと全体の数だけを書く。件数と比率は、何を数えたものか(全体か、その一部か)を示す。\n"
                        "   この障害の数値・時刻・装置・地域・原因は、資料にあるものだけを書く。通信用語や区間の役割は、資料になくても一般知識で"
                        "説明する。その文は「一般に〜を担う区間です」のように書いてこの障害で観測した事実と区別し、数値と根拠IDを付けない。"
                        "意味が確かでない用語は説明しない。用語の意味だけを並べず、値を述べる文の中に短く添える。",
        "tone": "   文体: 運用担当者への業務報告として、ビジネス日本語の「です・ます」調で統一する。常体(だ・である)、体言止めの文、"
                "くだけた表現は使わない。韓国語の直訳調を避けて次のように書く: 「〜ことが有力です」→「〜が原因である可能性が高いと"
                "考えられます」、「算出不可です」→「算出できておりません」、「確認してください」→「ご確認ください」、"
                "「今日」→「本日」。「〜となっております」「〜と判断されます」を続けて使わない。ハングルを一文字も混ぜない"
                "(「加入者」「異常兆候」「統合障害」など日本語の用語で書く)。",
        "md": "   箇条書き・太字は項目が3つ以上並ぶときだけ使う。見出しは使わない。HTMLとリンクは使わない。",
        "plain": "   平文の段落で書く。マークダウン記号(#, -, *, |, `)とHTML・リンクは使わない。段落は改行で分け、"
                 "各文に根拠の証拠IDを括弧で付ける。",
        "cap": "   回答全体は{n}字を超えない。",
    },
}


def block(style: dict[str, Any], lang: str = "ko") -> str:
    text = _TEXT["ja" if lang == "ja" else "ko"]
    explain = style.get("explain", True)
    lines = [OPEN, text["explain_length" if explain else "length"].format(lo=style["min_sentences"], hi=style["max_sentences"])]
    if explain:
        lines += [text["explain"], text["explain_rule"]]
    if style.get("guide", True):
        lines += [text["tone"]] if explain else [text["order"], text["tone"]]
    lines.append(text["md"] if style["markdown"] else text["plain"])
    if style["max_chars"]:
        lines.append(text["cap"].format(n=style["max_chars"]))
    if style["extra"]:
        lines.append(f"   {style['extra']}")
    lines.append(CLOSE)
    return "\n".join(lines)


def apply(message: str, style: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """(보낼 메시지, 기록용 style) — 바꾸지 않으면 메시지를 그대로 돌려준다."""
    style = {**DEFAULTS, **{k: v for k, v in (style or {}).items() if k not in RETIRED}}
    record: dict[str, Any] = {"applied": False, "settings": style}
    start, end = message.find(OPEN), message.find(CLOSE)
    if start < 0 or end < start or message.count(OPEN) != 1 or message.count(CLOSE) != 1:
        record["reason"] = "표지 없음"
        return message, record
    original = message[start:end + len(CLOSE)]
    lang = _lang(message, original)
    replaced = block(style, lang)
    record.update({"applied": True, "lang": lang, "original": original, "block": replaced, "same": original == replaced})
    return message[:start] + replaced + message[end + len(CLOSE):], record
