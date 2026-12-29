"""Display only. Keep the original transcript for review and action binding."""
import re

from .mail import plain
from .mail_sources import LINK


def compact_notice(msg):
    text=msg["text"]
    if not msg["mod"] or not re.match(r"(?is)^\s*(?:Hello,\s*)?You have been (?:permanently |temporarily )?banned from participating in ",text):
        return text
    header,sep,details=text.partition("Note from the moderators:")
    if not sep:
        return text
    duration=re.search(r"\bfor (\d+) days?\b",header)
    when=(duration[1]+"-day ban" if duration else "Permanent ban" if "permanently banned" in header else "Ban")
    link=re.search(r"\[your (comment|post)\]\((https://[^ )]+)\)",header)
    if link:
        when+=" · ["+link[1]+"]("+link[2]+")"
    details=details.split("If you have a question regarding your ban,")[0]
    details=re.sub(r"(?m)^> ?", "", details).strip()
    paragraphs=[]
    for line in re.split(r"\n\s*\n",details):
        if line.startswith(("Reasoned criticism is always welcome, but we've found",
                            "While we appreciate your positive contributions and reasoned criticism,",
                            "If you encounter other rule-breaking content, please don't respond")):
            continue
        if line.startswith("**Also, because of Reddit issues, the link before the ban"):
            paragraphs.append("Reddit’s link may point to the wrong item.")
            continue
        if line.startswith("Per our [ban policy]") and "we've imposed" in line:
            prior=re.search(r"banned for (\d+) days before",line)
            if prior:
                when+=" · follows "+prior[1]+" days"
            invite=re.search(r"request to be unbanned after ([^,]+),",line)
            if invite:
                when+=" · reapply after "+invite[1]
            continue
        if line.startswith("Your comments have violated our [be kind and harassment rule]"):
            when+=" · Rule 3"
            continue
        if line.startswith("These include comments like "):
            line="\n".join("• "+x for x in re.split(r'(?<=")[;,] (?:and )?(?=")',line[28:]))
        paragraphs.append(line)
    return when+"\n"+"\n".join(paragraphs)


def display(text):
    # Keep untrusted prose escaped, generate every link from a parsed Reddit ID.
    text=re.sub(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)",
                lambda m: ("" if m[1].startswith(("https://","http://")) else m[1]+" ")+m[2],text)
    text=text.replace("\\_","_")
    out=[]
    at=0
    for match in LINK.finditer(text):
        post=match["short"] or match["post"]
        sub="r/"+match["sub"]+"/" if match["sub"] else ""
        url="https://www.reddit.com/"+sub+"comments/"+post+"/"
        if match["comment"]:
            url+="_/"+match["comment"]+"/"
        out.extend((plain(text[at:match.start()]),"<"+url+">"))
        at=match.end()
        suffix=re.match(r"/?(?:[?#][^\s)\]>]*)?",text[at:])
        at+=suffix.end()
    out.append(plain(text[at:]))
    return "".join(out).strip()


AUTOMATIC="the bot"  # has a space, so it can't be a Reddit name


def speaker(msg):
    who=msg.get("moderator")
    if msg["mod"] and who==AUTOMATIC:
        return "Mod bot · Automatic reply"
    if not msg["mod"]:
        return "Member"
    return "Mod · u/"+plain(who) if who else "Mod team"
