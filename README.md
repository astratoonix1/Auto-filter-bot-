# Advanced Telegram Auto Filter Bot (Pro)

Indexes files from your channels and lets people find them by typing a name, in
private chat, in groups, or with inline mode.

## Features
- Colored buttons: blue, green and red (Telegram `style` buttons)
- Fast FTS5 word search; dots/underscores in file names no longer break search
- Type filters (video, audio, documents, photos), pagination, owner-only buttons
- "I did not catch this file" message with spelling suggestions and a request button
- Duplicate protection, edited-post updates, dead-link cleanup
- Index old files by forwarding them to the bot (admins)
- Group auto filter with per-group on/off (`/autofilter on|off`)
- Force subscription (multiple channels), anti-flood, ban/unban
- Auto-delete of delivered files, protect-content, custom caption
- Inline mode, `/popular`, admin panel (`/admin`), `/missed` wanted-files report
- Broadcast to users / groups / all with confirmation and flood handling
- Old database from the basic version is migrated automatically

## Movie posters (TMDB) and update channel
When a new video lands in a source (movie) channel, the bot reads the title and year from
the file name, fetches the poster, rating, genres and story from TMDB, and posts it in
`UPDATE_CHANNEL_ID` with a green **Get File** button. The button opens the bot and sends
the file. Set `TMDB_API_KEY` and `UPDATE_CHANNEL_ID`, and make the bot admin in that channel.
TMDB's free API is for non-commercial use and needs attribution (already added to every post);
commercial use needs a license from TMDB. TV episodes (S01E02) are not announced.

## Premium and moderation
`/addpremium USER_ID DAYS` (extends remaining time), `/removepremium`, `/premiumlist`,
users check `/myplan`. Premium files are not auto-deleted. `/ban` and `/unban` (by id or reply)
block someone from the bot; `/kick` removes a member from a group.

## Setup
1. Create a bot with @BotFather. For group search run `/setprivacy` -> Disable.
   For inline mode run `/setinline`.
2. Copy `.env.example` to `.env`, fill `BOT_TOKEN` and `ADMIN_IDS`.
3. Make the bot an **administrator** in every source channel, then put its id in `SOURCE_CHANNELS` (or use `/add_channel -100...`).
4. Run: `pip install -r requirements.txt` then `python -m bot.main`
   (or `docker compose up -d --build`).
5. Render: use the Dockerfile as a Background Worker, mount a disk at `/app/data`.

## Old files
Telegram bots cannot read channel history. Forward old files from the channel to the
bot in private chat (as admin); each indexed file gets a 👍 reaction.

## MongoDB (optional)
Set `MONGO_URI` (for example a free MongoDB Atlas cluster) and the bot stores everything in
MongoDB instead of SQLite, so data survives redeploys on hosts without a disk. Leave it empty to
keep using SQLite. In Atlas, allow your server's IP under Network Access (0.0.0.0/0 on free hosts).
The two engines are separate: existing SQLite data is not copied to MongoDB automatically.

## Tests
`python -m unittest discover -s tests -v`

## Notes
- SQLite is meant for a single instance; do not run multiple replicas.
- Only distribute content you own or have rights to share.
