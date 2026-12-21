"""Recognize a title consisting solely of a generic stream plug and a channel link."""
import re

# Require a direct channel CTA and allow only generic lead-ins. A specific boss,
# mechanic or other description takes the whole title out of this rule.
AD_TITLE = (
    r"^\s*(?:(?:just |here is |here['’]s )?(?:a (?:video|clip|highlight) (?:of|from) )?"
    r"(?:my |our )?(?:live[ -]?)?stream(?:ing)?(?: (?:on|of|playing))?[ .,!:-]+)?"
    r"(?:(?:poe|path of exile)\s*2?[ .,!:-]+)?"
    r"(?:(?:pretty |really |very )?(?:fun|great|good) game(?: to play)?[ .,!:-]+)?"
    r"(?:please )?(?:follow (?:me|us)(?: on)?|subscribe to (?:my|our) (?:channel|stream))"
    r"[ !,:-]+(?:https?://)?(?:www\.)?(?:youtube\.com/@[\w.-]+|twitch\.tv/[\w-]+)"
    r"/?[ !.]*$"
)
TITLE_REASON = "Self-promotion policy: bad title"
TITLE_NOTICE = (
    "Rule 9 asks you to tell people what they’ll see in your clip. "
    "Could you put the standout moment, build or fight in the title instead of asking for follows?"
)


def is_channel_ad(title):
    return bool(re.fullmatch(AD_TITLE,title,re.I))


def with_title_reason(catalog):
    """Supplement a frequency-only Rule 9 without changing the wiki or comment menu."""
    from dataclasses import replace
    from ..removal_reasons import RemovalReason

    titles=[r.title.casefold() for r in catalog.applicable_reasons("submission") if r.key=="9"]
    if (catalog.source!="toolbox_wiki" or titles!=["self-promotion policy: too frequent or new user"]):
        return catalog
    reason=RemovalReason("9",TITLE_REASON,TITLE_NOTICE,True,False)
    ix=next(i for i,r in enumerate(catalog.reasons) if r.key=="9" and r.remove_posts)
    return replace(catalog,reasons=[*catalog.reasons[:ix],reason,*catalog.reasons[ix:]])
