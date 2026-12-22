"""Offer a rule to review. Never take an action based on a report."""
import re

from .stream_promo import TITLE_REASON

RULES = {
    "1": ("Proper use of Path of Exile and the Subreddit", "Rule 1 covers requests for cheats and links to prohibited services."),
    "9": (TITLE_REASON, "The title needs to explain what makes this clip worth watching."),
    "1d": ("Path of Exile account issues", "Check whether this is a personal account issue for support."),
    "2a": ("Accusations require media evidence", "A player name alone doesn’t show what happened."),
    "3b": ("Be Kind Rule", "Check for a personal attack. Leave criticism of the game up."),
    "3a": ("Harassment", "Check the surrounding replies for targeted harassment."),
    "7": ("Duplicate topics", "Check the earlier thread. Keep posts that add new information."),
    "4": ("Content must feature ", "Check the subject and any image or video. Keep it if it meets the game and media requirements."),
    "8": ("Do not trade, sell, or request items/services", "Look for an actual offer or request. Discussion of trading is fine."),
    "10": ("Crafting showcases", "Check the post and the author's comments for crafting steps before removing."),
    "11": ("AI-generated content and tools", "Check for an explanation of the work and how a tool differs from existing ones. A report alone doesn't establish AI use."),
    "12": ("Explicit content", "Check whether the content or comment crosses the explicit content rule."),
    "8a": ("short question", "Check whether this belongs in the questions thread. Keep useful guides."),
    "5a": ("Incorrect flair", "Check whether changing the flair would solve this."),
    "5": ("Low effort content", "Check for useful details before removing for low effort."),
}


def reasons(p):
    return {re.sub(r" x\d+$", "", str(t).strip()).casefold()
            for t in (*p.user_reports, *p.mod_reports) if str(t).strip()}


def disputed(p):
    return p.kind == "submission" and any(
        re.search(r"\b(?:misinformation|misleading content|rule 6)\b", r) for r in reasons(p))


def busy(p):
    return (p.score or 0) > 500 or (p.num_comments or 0) > 100


def creation_context(text):
    return bool(re.search(
        r"(?i)\b(?:ai[- ]generated|generated (?:using|by|with)|made (?:using|with) (?:ai|chatgpt)|"
        r"(?:i|we)(?:'ve)? (?:made|built|created|launched|released|developed) (?:an? |this |my |our )?"
        r"(?:new )?(?:tool|app|calculator|planner|website|extension|overlay)|my (?:tool|app|website))\b", text))


def hold_warning(p):
    if p.kind!="submission":
        return ""
    if p.held_by and any(re.search(r"(?i)u/reddit: remove(?:link|d)? .*?\(ban evasion\)",line)
                         for line in p.action_log):
        return "Reddit flagged possible ban evasion. Check the account history before restoring the post."
    if not p.author or p.author=="[deleted]":
        return "The author is unavailable. Check whether the post still exists before taking action."
    return ""


def rule_hint(p):
    if hold_warning(p):
        return None
    if p.kind=="submission" and p.advice:
        return p.advice["rule"] if p.advice.get("rule") in RULES and not disputed(p) else None
    text=p.title+" "+(p.snippet or "") if p.kind=="submission" else p.snippet or ""
    # A report is an allegation. In particular, don't let list order choose
    # a notice when moderators need to weigh conflicting reasons.
    if disputed(p) or len(reasons(p)) > 1:
        return None
    if any("ai-generated content" in r for r in reasons(p)) and not creation_context(text):
        return None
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
        ("11",r"AI-generated content and tools must show human effort"),
        ("12",r"explicit content"),
        ("10",r"item showcases|crafting showcases require steps"),
        ("8",r"do not (?:offer, )?trade, sell, or request items/services"),
        ("4",r"content must feature"),
        ("5",r"low effort content|short, common, or clickbait"),
        ("8a",r"short questions?|price check|rule 8a"),
    ):
        if re.search(r"(?i)\b(?:"+pattern+r")\b",log+" "+reports):
            if key=="11" and not creation_context(text):
                continue
            if p.kind=="comment" and key not in ("3a","8a","12"):
                continue
            return key
    if (p.kind=="submission" and len(text)<260 and (p.num_comments or 0)<5 and
            re.match(r"(?i)^\s*(?:how (?:do|can|does|much)|where (?:do|can|is)|can i|is (?:this|there)|what (?:is|does)|why (?:is|does))\b",text)
            and "?" in text):
        return "8a"
    return None


def matches_notice(title,key,advice):
    title=title.strip().casefold()
    expected=RULES[key][0].casefold()
    if key=="3b" and (advice or {}).get("variant")=="accusation":
        return title=="be kind (accusation)"
    if key=="3b" and (advice or {}).get("variant")=="inflammatory":
        return title=="be kind (inflammatory)"
    if key=="8a":
        return expected in title
    if key=="4":
        return title.startswith(expected)
    if key=="8":
        title=title.replace("do not offer, trade,", "do not trade,")
    return title==expected


def matching_reason(reason_set,kind,key,advice=None):
    if key not in RULES or reason_set.source!="toolbox_wiki":
        return None
    choices=[r for r in reason_set.applicable_reasons(kind) if r.key.casefold()==key and
             matches_notice(r.title,key,advice) and r.text.strip()]
    return choices[0] if len(choices)==1 else None

def suggests_removal(p):
    advice=p.advice or {}
    if not rule_hint(p) or p.handled or busy(p) or not advice.get("why"):
        return False
    visual=advice.get("image_reviewed") and (
        (advice.get("variant")=="identity_only" and advice.get("context_checked")) or
        (advice.get("rule")=="4" and advice.get("redirect")))
    if len(reasons(p))>1 and not (visual or advice.get("recommendation")=="remove"):
        return False
    return (advice.get("action")=="remove" or advice.get("recommendation")=="remove"
            or (advice.get("variant")=="accusation" and bool(advice.get("quote"))))


def suggests_approval(p):
    advice=p.advice or {}
    return (not p.handled and not busy(p) and not rule_hint(p) and not hold_warning(p)
            and (not disputed(p) or advice.get("claim_cleared")) and bool(advice.get("why"))
            and (advice.get("action")=="approve" or advice.get("recommendation")=="approve"))


def review_guidance(p):
    """Give a concrete next check without treating a report as proof."""
    if warning:=hold_warning(p):
        return warning
    if disputed(p) and not suggests_approval(p):
        if p.held_by or p.removed:
            return "Check the disputed claim against the discussion before deciding whether to restore it."
        return "Check the claim against the replies. Ask for evidence or a correction if needed. A report alone doesn't settle it."
    if p.kind=="submission" and p.advice:
        if not p.advice.get("why"):
            return "No verified recommendation. Check the post against the rules before deciding."
        key = rule_hint(p)
        if suggests_removal(p):
            label=f"Remove under Rule {key}"
            if key=="8a":
                label+=" and redirect to the Questions Thread"
        elif suggests_approval(p):
            label="Approve"
        else:
            label=f"Rule {key}" if key else "Review needed"
        if p.advice.get("manual_notice") and suggests_removal(p):
            label+=" via Remove + reason…"
        from discord.utils import escape_markdown
        quote=p.advice.get("quote")
        detail="\n> "+escape_markdown(quote,ignore_links=False) if quote else ""
        return label + " · " + p.advice["why"] + detail
    if len(reasons(p)) > 1:
        return ""
    key = rule_hint(p)
    if not key and any("ai-generated content" in r for r in reasons(p)):
        return "No clear sign of a tool release or AI creation in the text. Check any media. Approve if there’s no violation."
    if key:
        text = f"Rule {key} · {RULES[key][1]}"
        if p.kind == "comment" and p.review_reason and "Other comments" in p.review_reason:
            return "Other replies here were removed. " + text
        return text
    if p.review_reason and ("Busy discussion" in p.review_reason or "Reports hid" in p.review_reason):
        return p.review_reason
    if p.held_by:
        log = " ".join(p.action_log).casefold()
        if "possible moderation feedback" in log:
            return "Keep criticism of the rules or mod team up. Check for personal attacks or private details."
        if "reputation filter" in log or "crowd control" in log or "new user" in log:
            return "Check for spam, repeat submissions and off-topic links. Approve ordinary posts even from new accounts."
    reports = " ".join([*p.user_reports, *p.mod_reports]).casefold()
    if "self-promotion limits" in reports:
        return "Check how often the author posts their own work here. Use the reason picker if they exceed the limit."
    if "spam" in reports:
        return "Check the link and recent submissions for spam. A report alone doesn't warrant a spam removal."
    if p.review_reason and "Check the filter in the audit log" not in p.review_reason:
        return p.review_reason
    if p.held_by:
        return ""
    return "Review the reported text in context. Approve if the report doesn’t apply."
