# Reddit Mod from Discord

A Discord bot that lets a mod team moderate a subreddit without leaving Discord. Each reported post or comment shows up in the mod channel as one message, with the content, the report reasons, and buttons. Pressing a button takes the action on Reddit and updates the message to show who did it.

[Working on modmail? Start with the code map and offline tests.](MODMAIL.md)

From the message, a mod can:

- Approve, remove, mark as spam, or lock the item.
- Remove it with a Toolbox removal reason or a subreddit rule as the reason, and send the removal message.
- Ban the user, with a duration and a message.
- Send modmail to the user, or reply to the item as the mod account.
- Mark the item handled, so the rest of the team can see it's covered.

The message also shows the item's status and any mod log entries for it. Buttons keep working after a restart.

## Removal reasons

Choose **Remove + reason** to select a notice. When the filter or report points to one rule, tap that rule on the card to preview it. If several templates share the number, the shortcut also checks the title. Use **More actions** to choose another reason, remove silently, mark spam, lock the item or reply without removing it.

Edit the reason before submitting. A post notice includes the standard Toolbox intro and footer. A comment reply never locks the parent post. The card shows the result when Reddit confirms the action. Open the item to see the whole discussion, including the parent of a reported comment. **Mark Unhandled** brings the full preview back.

## Feedback megathread

Type `/condense` with no arguments to choose a subreddit from a menu and see what today's posts would add to the subreddit's feedback megathread. That's a dry run on a page that only mods can see, and nothing can be published from it. Pick `for-real: True` to get a draft with a button that publishes it and removes the duplicate posts marked in it. Set `FEEDBACK_REQUESTS=true`, or `feedback_requests` per setup. Mods need the wiki permission.

With feedback requests enabled and `feedback_dm_user_id` set to a linked moderator's Discord ID on a Devvit setup, the bot also checks the top 50 posts of the day every six hours. It checks common issues like server outages directly. For other themes, opt in with a comma-separated list of setup IDs in `FEEDBACK_MODEL_SETUPS` and the shared Reddit project key in `MAIL_ADVICE_KEY`. Only short public excerpts and listing numbers go into the model request. A scan needs no wiki page. The relay skips paid scans during the daily alert cooldown and limits retries across restarts. If at least five different authors raised the same issue, it sends the moderator a private list of all matching posts with linked titles and a preview button. The button shows the matching public draft lines first, then the open discussions in Discord. If the last preview missed any of the links, it requests a fresh dry run. No action is taken. The standalone command in DMs previews the full day. They check the configured recipient, linked account and current mod role. Use the server for a publishable draft. There's no ping and at most one suggestion per setup per day. The alert itself never starts a preview or falls back to a shared channel.

The drafting is done by another app in the subreddit. This bot's [Devvit app](#moderating-through-the-devvit-app) writes each request to the mod-only wiki page `feedback_request` as `{"id", "action": "preview", "draft" or "publish", "draftedAt"}`, and the other app answers on `feedback_request_status` with `{"id", "isDone", "message", "draftedAt"}`. `draftedAt` says which draft to publish, so a button never publishes a newer one that nobody read.

## Setup

You need Python 3, a Discord bot token, and a Reddit app.

1. Copy `.env.example` to `.env`.
2. Fill in `DISCORD_TOKEN`, `DISCORD_MOD_CHANNEL_ID`, `DISCORD_ALLOWED_ROLE_IDS`, `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` and `REDDIT_REFRESH_TOKEN`. Only members with an allowed role can press the buttons. Role ids belong to one Discord server, so update them if you move the bot.
3. Run `make run-bot`.

To run it in Docker, use `make docker`, which builds the image and starts the container. `make build-docker` and `make run-docker` do the two steps separately, and `make stop-docker` stops the container. The container keeps its data in `./data` on the host.

Two slash commands are available: `/modsync` polls Reddit right away, and `/modhealth` shows the bot's status.

## Settings

All of these are optional and go in `.env`.

- `REDDIT_SUBREDDIT`: the subreddit to watch.
- `POLL_INTERVAL_MINUTES`: how often to check for reports. Default 5.
- `POST_REPORT_THRESHOLD` and `COMMENT_REPORT_THRESHOLD`: how many reports an item needs before it's posted. Default 1.
- `MAX_REPORTS_PER_POLL`: Default 100.
- `MAX_ITEM_AGE_HOURS`: ignore items older than this. Default 72.
- `MODLOG_FETCH_LIMIT` and `MODLOG_MAX_AGE_DAYS`: how much mod log history to keep for the message. Defaults 100 and 30.
- `DISCORD_SILENT_NOTIFICATIONS`: post without notifying the channel.
- `ALERT_DM_USER_ID`: a Discord user ID to DM when a subreddit's report checks have failed for about ten minutes, or when posts or comments that filters hold stop getting decisions, and again when that recovers. Off by default.
- `DB_PATH` and `VIEW_STORE_TTL_HOURS`: where the SQLite database lives and how long message state is kept. Defaults `data/reddit_mod_from_discord.sqlite3` and 168.

## Getting a Reddit refresh token

Actions happen as the Reddit account that authorizes the token, so authorize it while logged in as the account you want the actions to come from. That account needs the `wikiread` scope to load Toolbox removal reasons, and `submit` to post replies.

Reddit may ask you to register for API access before it lets you create an app. See https://www.reddit.com/r/reddit.com/wiki/api/.

1. Create a Reddit app of the web app type, with the redirect URI `http://localhost:8080`.
2. Put its client id and secret in `.env`. If you used a different redirect URI, set `REDDIT_REDIRECT_URI` too.
3. On the machine you're sitting at, not inside the container, run:

```
make ensure-venv install
set -a && . ./.env && set +a
PYTHONPATH=src .venv/bin/python tools/obtain_refresh_token.py
```

4. Copy the printed `REDDIT_REFRESH_TOKEN` into `.env`.

You can use `REDDIT_USERNAME` and `REDDIT_PASSWORD` instead, but a refresh token is better for a long-running service, and it wins if both are set.

## Moderating through the Devvit app

Reddit is closing its public Data API. The Devvit app in [devvit/](devvit/README.md) can take the bot's Reddit calls instead: the bot posts each call to the app's external endpoint, and the app acts as its own account in the subreddit it's installed in.

- `DEVVIT_EXTERNAL_TOKEN`, or `devvit_external_token` per setup: a managed token for the app, made on the app's Developer Settings page. It's sent in the `Authorization` header. A setup that talks to a different app needs that app's token.
- `DEVVIT_EXTERNAL_URL`, or `devvit_external_url` per setup: `https://<app>-<subreddit id without t5_>-external.devvit.net/external/rpc`. Setting it switches that setup to the app.
- `reddit_mod_accounts` per setup, or `REDDIT_MOD_ACCOUNTS` as `discord_id:reddit_name,...`: the Reddit account of each Discord mod, as `{"<discord user id>": "<reddit username>"}`. Every action names the mod who pressed the button, and the app in devvit/ only acts for a moderator of the subreddit with the permission the action needs, so a mod with no entry can't act through it. Leave it unset for an app that doesn't check who is acting.
- `DEVVIT_REMOVAL_MESSAGES`: the Data API sends removal messages as u/<subreddit>-ModTeam, which an app can't. While this is off and Reddit credentials are set, removal messages still go through the Data API. When it's on, the message is a reply from the app's account, stickied on posts.

## Several subreddits or servers

One bot can serve several subreddits, in one Discord server or several. Copy `multi_server_config.json.example` to `multi_server_config.json` and set `MULTI_SERVER_CONFIG_PATH=multi_server_config.json` in `.env`. `make run-docker` mounts the file automatically.

Each top-level key is a setup name, and its values override the `.env` defaults for that setup. Give every setup a `discord_guild_id`, unless the setup name is the guild id itself. Two setups can share a guild to cover two subreddits in one server. Only the Discord token, `DB_PATH`, `VIEW_STORE_TTL_HOURS`, `ALERT_DM_USER_ID`, the demo options and `DEBUG_LOGS` can't be overridden. If a setup is missing a required value after merging, the bot won't start and logs which setups are incomplete.

```json
{
  "main": {
    "discord_guild_id": 123456789012345678,
    "discord_mod_channel_id": 111111111111111111,
    "discord_allowed_role_ids": [222222222222222222],
    "reddit_client_id": "app_client_id",
    "reddit_client_secret": "app_client_secret",
    "reddit_refresh_token": "refresh_token_here",
    "reddit_user_agent": "reddit-mod-from-discord/0.1 by u/mod_account",
    "reddit_subreddit": "example_subreddit",
    "poll_interval_minutes": 5,
    "post_report_threshold": 2,
    "comment_report_threshold": 2
  }
}
```

## Testing

If you delete Discord messages while testing and want the bot to treat those items as new again, clear that setup's history with `CLEAR_SETUP_ID=main make clear-history`. The id has to match a key in `multi_server_config.json`.

### Checking recent holds

Use `/held` in the configured mod channel with a configured moderator role. Only you see the reply. It checks up to 24 posts and links up to 12 verified holds, starting with the oldest from the current queue. The first 15 minutes are reserved for normal checks. Older holds can appear here even after the 24-hour window for scheduled cards. A title opens the existing active Discord card when available. “Handled here, still held” means Reddit still shows the hold after someone handled the card in Discord.

The queue snapshot covers up to 100 posts. If coverage is limited, recent AutoModerator log entries provide additional leads. Native Reddit filters always require a queue match. The summary shows how many candidates were checked and how many could not be verified.

## Modmail

**Unban + reply + close** opens an editable message and an optional private Reddit mod note. Submit to lift the displayed member’s ban in this community. The app checks your mail and user-management permissions, the latest message and the original ban again. It verifies the unban before replying as the team, then archives only if the reply is still the latest message. The card shows each confirmed step. If a step is unconfirmed, check Reddit before trying again. A normal reply or a close never lifts a ban.

In the configured mod channel, run `/modmail subreddit:examplesub`. Set `appeals` to true to check appeals. Only you see the list and messages. Pick a conversation to read recent messages without marking it read. Use the Reddit link for full context and internal notes.

When the member wrote last, **Write reply** opens a form. Submitting it sends a reply to that member as the mod team and leaves the conversation open. The form can suggest asking for a link on a simple missing post question. Nothing sends on its own.

This requires the Devvit connection, an explicit moderator role and a Discord ID in `reddit_mod_accounts`. The linked account needs mail or full permissions on the selected community. The app checks again before sending. If the conversation changed or a send is unconfirmed, open it in Reddit before trying again.

For questions about a missing post or comment, the conversation can show up to two items by that member in the same subreddit. **Member link** means they supplied the permalink. **Possible match** means Reddit found a recent item. Check which one they mean before replying. The current status comes from Reddit. The last two decisions come from the local mod log and can lag.

A single linked post can get an editable reply about its approved or filtered status. Open a linked or possible post directly from the private view. Incoming cards may suggest confirming a possible match. On a missing post or comment question without a link, **Ask for link** opens an editable message. Use it if you still need a link after checking the context. The app checks linked items again on submit.

### Incoming mail cards

Set `discord_mail_channel_id` for each community to a private text channel accessible to the bot and moderator role. Leave it unset to disable cards. The Devvit app uses the configured Discord webhook and bot ID to pass along new member events. The relay accepts these only from its configured webhooks.

The private channel shows the latest message, links to possible matches and explains any recommendation. Check the match before deciding. **Approve only** restores the post and leaves the conversation open. A match that needs manual review skips that shortcut. **Approve + reply + close** opens an editable draft. On submit, the bot checks both permissions, approves the post and verifies approval before replying. **Close only** archives in one tap after checking that the conversation is current. It sends no reply. **Reply + close** opens an editable form and archives after confirming the reply. Neither changes a ban. **Reply** opens the displayed draft for editing. **Custom reply** starts empty when there’s no independent draft. A reply that promises to restore a post only appears in the approval form. Submitting sends the message as the mod team.

Each inbox entry opens a Discord thread for one Reddit conversation. A follow-up brings the same thread back to the inbox. Closing archives the thread. **Private note** writes a mods-only message to Reddit. Check the panel footer to see whether ordinary thread messages stay in Discord or are mirrored as private notes. Only explicit replies go to the member. The bot checks the acting moderator and conversation again before sending.

The linked server owner must have a moderator role and Reddit mail permission for background reads. Keep channel visibility limited to configured moderator roles, linked moderators and the relay bot. The relay checks explicit grants before posting. If a second moderation bot already has an explicit member grant, list its ID in `DISCORD_MAIL_BOT_VIEWERS` (comma separated). The relay checks that it is a bot. This grants no permissions. Server administrators can always see private channels. A burst of messages updates one card. A check every ten minutes catches missed alerts and direct replies to recent mail.

The relay stores IDs, revision and any canned suggestion for up to 30 days. The displayed messages stay in Discord until edited or removed.

### Inbox recommendations

Enable per setup with `MAIL_ADVICE_SETUPS` (comma separated setup IDs) and `MAIL_ADVICE_KEY` in the private runtime environment. Without both settings, cards use local evidence only. Each enabled setup has a daily budget of 50 assessments, including failed attempts. When both PoE inboxes are enabled they share 100 assessments per UTC day, with 10 reserved for each inbox. Offline mail replays have their own 30 checks per setup per day and share the same project spending cap. An assessment uses a draft and an independent check, with an optional follow-up rewrite. GPT-6 Luna drafts a reply and recommends a next step. Decisions checks supporting evidence, the wording and whether the exchange can be closed. Confidence is a signal for the moderator, not a measured success rate.

This sends the community rules, member-visible conversation excerpts, relevant item text and filter context to OpenAI. The relay strips common identifiers, contact details and links. Free text can still contain personal information. Internal notes stay out. The relay logs request IDs, token usage and result labels. Only the draft, revision, routing IDs and a decision binding are retained with the card.

A disputed approval gets neutral manual controls and a conditional draft. The model never gets to choose a post ID. A single eligible AutoModerator removal, the correct member and the same live revision are required. A changed removal history invalidates the action. A moderator must submit any generated reply. Automatic routine replies run separately and use fixed wording.

The inbox opens the latest member turn in the case thread. The recommendation, source links and editable draft follow it. Earlier direct Reddit links can supply context for review, including the parent of a cited comment. A link alone can never authorize an approval. If the linked post was deleted, the team’s reference can still explain the exchange. The bot does not recover its text.

When a member links an AutoModerator notice, the card checks the parent comment against the member and community. Lock questions include recent locked posts. Set `MAIL_AUTOMATIC_LOCK_ACCOUNTS` to the comma-separated names of bots that lock discussions after multiple participants have comments removed. Other locks get no assumed explanation.

After a mod replies, **Close only** stays available for that turn. A new member message invalidates it. If a filtered item was approved since the card appeared, the next check replaces the stale action. Private account matches stay out of the suggestion model and the member draft. Review recent conduct before asking someone to retry.

### Post review cards

Set `held_digest` to true for a Devvit setup with a private mod channel and moderator roles. Posts still filtered after 15 minutes get regular cards with the reason for review, post preview and the usual controls. A busy discussion with recent removals can surface a specific unresolved comment with two reports and a link to the exchange. Earlier removals alone never generate a card for the parent post. Reports on the same post use the same card. The bot never counts a filter or a discussion check as a user report.

Each scheduled poll adds up to two silent review cards per setup. The bot checks the current state first and skips the historical backlog. Report thresholds for the normal feed are unchanged.

Mixed reports and disputed factual claims open the full reason picker. A report about generated content needs evidence of creation in the text before the card offers its rule. **Ask for evidence…** opens an editable public reply. Submitting it leaves the post up and the reports open.

For busy disputed posts, set `DISCUSSION_EVIDENCE_SETUPS` to the comma-separated Devvit setup IDs and provide `MAIL_ADVICE_KEY`. On a busy post, the bot can link a public reply with relevant evidence. It sends short masked public excerpts for selection and checks the suggestion against the selected reply. Report reasons and mod logs stay local. Each setup allows eight checks per UTC day, including failed attempts. Results expire after six hours. If the checks fail, the ordinary review controls still work.

### Routine replies

The optional **Reply to routine modmail** setting defaults to off. In that mode the app logs only a result label for new routed conversations. Turning it on allows up to five replies per UTC day per community. It can link a fresh Questions Thread pinned by AutoModerator or ask for a missing link when a member asks only about a removal and there are no recent items to check. Automatic replies leave the conversation open. If a write times out, check Reddit before following up. Automatic and manual replies share a 24-hour lock on the last message.

### Inbox follow-ups

For an open message with no suggested reply, Quick reply opens an editable template. Submitting it leaves the conversation open. Appeal context includes current status where available and matching dates within the last 100 local bans and unbans. Missing dates do not mean there was no ban.

Exact first messages from the same member with the same subject on the same setup within two minutes link to the original. The copy remains open until a moderator closes it. The relay saves a digest for this comparison and remembers which conversation a duplicate belongs to. Closing the copy leaves a link back to the original. New information stays separate.

The usual inbox check also checks up to four existing conversations per setup in rotation over the last two weeks. This catches replies and archives made on Reddit. It never archives anything itself. Short, linked, unedited comments removed by AutoModerator can be restored from the inbox after checking the log and reports. The reply stays editable and only goes out after approval is confirmed.

### Report preview

Use `/reports` in a private mod channel to see recent reported posts, including those below the alert threshold. Select a title to open its usual shared card. The list is private to you. Report review doesn't approve, remove, send notices or ignore reports.

Set `REPORT_PREVIEW_SETUPS` to the comma-separated setup IDs for the pilot. It uses the existing private review configuration, scheduled Devvit polling, held-post review access and model key. Remove the setup IDs to stop the pilot. Preview records expire after 32 days.

A new reason or edit changes the evidence. More reports for the same reason only change priority. The preview considers two reads per revision per day, reserves a cent per attempt and limits its own estimated model spend to four dollars per rolling 31 days. A missing usage record stops further paid review. The existing automatic actions and alert thresholds stay in place. Images, prior decisions, high-engagement cases, conflicting counts, staff reports and serious safety concerns stay with a moderator.

### Post criteria

The source for shared post guidance is `src/postCriteria.json` in
`aitomoderator/aitomoderator-devvit`. Run
`python3 tools/sync_post_criteria.py /path/to/devvit-checkout` before releasing.
Use `--write` to pin reviewed changes, then run the tests and commit the
generated JSON. Production never fetches live instructions from GitHub.

A moderator may choose to redirect a focused build choice. The automatic
review has a narrower single-answer requirement. Changing the card must
never grant permission to act on a post.
