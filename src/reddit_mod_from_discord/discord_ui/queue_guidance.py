"""Offer a rule to review. Never take an action based on a report."""
import re

RULES = {
    "3b": ("Be Kind Rule", "Check for a personal attack. Leave criticism of the game up."),
    "3a": ("Harassment", "Check the surrounding replies for targeted harassment."),
    "7": ("Duplicate topics", "Check the earlier thread. Keep posts that add new information."),
    "8a": ("short question", "Check whether this belongs in the questions thread. Keep useful guides."),
    "5a": ("Incorrect flair", "Check whether changing the flair would solve this."),
    "5": ("Low effort content", "Check for useful details before removing for low effort."),
}


def rule_hint(p):
    text=p.title+" "+(p.snippet or "") if p.kind=="submission" else p.snippet or ""
    log=" ".join(x for x in p.action_log if re.search(r"(?i)u/automoderator: remove(?:link|comment) ",x))
    reports=" ".join(str(x) for x in [*p.user_reports,*p.mod_reports])
    if (re.search(r"(?i)\b(?:possible flaming|personal attack|be kind|rule 3b|possible accusation)\b",
                  log+" "+reports+" "+(p.review_reason or "")) or
        re.search(r"(?i)\byou(?:'re| are)? (?:an? )?(?:fucking )?(?:idiots?|morons?|clowns?|losers?)\b",text)):
        return "3b"
    for key, pattern in (
        ("3a",r"harassment|rule 3a"),
        ("7",r"duplicate topics?|duplicate threads?|rule 7"),
        ("5a",r"incorrect flair|wrong flair"),
        ("5",r"low effort content|short, common, or clickbait"),
        ("8a",r"short questions?|price check|rule 8a"),
    ):
        if re.search(r"(?i)\b(?:"+pattern+r")\b",log+" "+reports):
            if p.kind=="comment" and key not in ("3a","8a"):
                continue
            return key
    if (p.kind=="submission" and len(text)<260 and (p.num_comments or 0)<5 and
            re.match(r"(?i)^\s*(?:how (?:do|can|does|much)|where (?:do|can|is)|can i|is (?:this|there)|what (?:is|does)|why (?:is|does))\b",text)
            and "?" in text):
        return "8a"
    return None


def matching_reason(reason_set,kind,key):
    if key not in RULES or reason_set.source!="toolbox_wiki":
        return None
    expected=RULES[key][0].casefold()
    choices=[r for r in reason_set.applicable_reasons(kind) if r.key.casefold()==key and
             (expected in r.title.casefold() if key=="8a" else r.title.casefold()==expected)]
    return choices[0] if len(choices)==1 else None
