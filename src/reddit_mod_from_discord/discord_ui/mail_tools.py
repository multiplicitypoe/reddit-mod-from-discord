"""Small, editable replies and exact repeat detection for the inbox."""
import hashlib
import discord

TEMPLATES={
    "link": ("Ask for a link","Hey, could you send the link to the post or comment you mean? We’ll check what happened."),
    "appeal": ("Appeal details","Hey, what would you like us to reconsider, and what’s changed since the ban?"),
    "details": ("Ask for context","Could you share a bit more detail about what happened and when? That’ll help us look into it."),
    "support": ("Game account help","Hey, we only moderate the subreddit. For help with your game account, please contact the game's support team directly."),
    "thanks": ("Acknowledge a report","Thanks for flagging this. We appreciate the heads-up."),
}


def quick_replies(callback):
    menu=discord.ui.Select(custom_id="inbox:templates",placeholder="Quick reply · edit before sending",
        row=3,options=[discord.SelectOption(label=label,value=key) for key,(label,_) in TEMPLATES.items()])
    menu.callback=callback
    return menu


def repeat_key(thread):
    if len(thread["messages"])!=1 or not thread.get("canReply") or not thread.get("single"):
        return None
    body=thread["messages"][0]["text"].strip()
    if not body:
        return None
    values=(thread["member"].casefold(),thread.get("subject"),body)
    return hashlib.sha256(repr(values).encode()).hexdigest()


def repeat_card(sub,thread,created,url):
    data=discord.Embed(title=thread["subject"][:200] or "Duplicate message",
                       url="https://mod.reddit.com/mail/perma/"+thread["id"],
                       description="**Duplicate** · Same member, subject and message. Reply on the original. This copy is still open.",
                       timestamp=created,colour=discord.Colour.light_grey())
    data.set_author(name=f"r/{sub} • u/{thread['member']}")
    return data,discord.ui.Button(label="See original",url=url)
