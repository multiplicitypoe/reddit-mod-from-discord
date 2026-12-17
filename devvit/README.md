# Reddit Mod from Discord: Devvit app

This is the Reddit side of [Reddit Mod from Discord](../README.md), running on Reddit's Developer Platform. Once a post or comment has as many reports as the bot needs to make a card, the app posts it to a Discord webhook with the title or text, the author, the report count and the latest reason. Each item is posted once, however many more reports it gets.

The Discord bot in this repository picks the message up by its footer, `rmfd:v1 <fullname> r/<subreddit>`, posts its own message for the item with the moderation buttons in the mod channel, and deletes the original. Put the webhook in a channel only the bot can see and list it in the bot's `DEVVIT_WEBHOOK_URLS`, and mods only ever see the finished card.

## Who can act

Every action from the bot names the Reddit account of the mod who pressed the button. The app looks that account up in the subreddit's mod list and runs the action only if it has the permission the action needs: posts for approving, removing, locking, ignoring reports and replying, access for bans and mail for modmail. Removal notes and ban notes end with that mod's name, since the mod log shows the app's account.

## Settings

- `discordWebhook` (secret): the URL of a webhook in a channel the bot can read. A channel hidden from mods keeps the app's messages out of sight.
- `discordBotUserId`: the Discord user ID of the bot. Each message mentions the bot, which lets a bot without the Message Content intent read it. Leave empty for no mention.
- `postReportThreshold` and `commentReportThreshold` (per subreddit, default 3 and 5): set them to the bot's own thresholds for that subreddit.

## Develop

```
npm install
npm test
npx devvit playtest r/<test subreddit>
```
