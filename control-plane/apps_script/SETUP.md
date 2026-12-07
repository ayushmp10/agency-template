# Outreach setup (about 10 minutes, once)

## 1. Notion: allow comments, so you get phone notifications

1. Open https://www.notion.so/profile/integrations and click the integration your pipeline uses (the one whose key is `NOTION_API_KEY` in `control-plane/.env`).
2. Under **Capabilities**, tick **Read comments** and **Insert comments**. Check that **User information** is set to at least "Read user information without email addresses". Save.
3. In the Notion app on your phone: **Settings > Notifications**, turn on mobile push for **mentions** (and comments).

## 2. Google Apps Script: the part that sends from your Gmail

Do this signed in to the Gmail account you'll send from.

1. Go to https://script.google.com and click **New project**. Click "Untitled project" at the top and name it **Apex Digital outreach**.
2. Click the gear (**Project Settings**) on the left and tick **Show "appsscript.json" manifest file in editor**.
3. Click **< > Editor** on the left.
   - Click `appsscript.json`, select everything, and replace it with the contents of `control-plane/apps_script/appsscript.json`.
   - Click `Code.gs`, select everything, and replace it with the contents of `control-plane/apps_script/Code.gs`.
   - Press Cmd+S.
4. Gear (**Project Settings**) again, scroll to **Script Properties**, **Add script property**:
   - `NOTION_TOKEN` = the value of `NOTION_API_KEY` in `control-plane/.env`
   - `TEST_TO` (optional but recommended) = a second email address you own, such as your school email. Test emails go there so you can reply from it and try the whole reply flow.
   Save.
5. Back in the Editor, pick **setup** in the function dropdown next to **Run**, then click **Run**.
   - Google asks for permission. Choose your account. You'll see "Google hasn't verified this app": that's expected for a script only you use. Click **Advanced**, then **Go to Apex Digital outreach (unsafe)**, then **Allow**.
   - The log at the bottom should end with: `Connected to Notion. The 15-minute timer is on. Test mode: true ...`

That's the whole setup. It now runs every 15 minutes on Google's servers.

## 3. Test it (still in test mode, nothing reaches a business)

1. In Notion, open River House (already written and waiting as **Needs contact**), put any address in **Contact Email** (yours is fine), and set **Outreach Status** to **Queued**.
2. Within 15 minutes (or pick **tick** and Run to do it now), the email arrives at your `TEST_TO` address with `[TEST for ...]` in the subject.
3. The nudge follows about 15 minutes later in the same thread (5 business days in live mode).
4. Reply to it from the `TEST_TO` account, for example "Looks great, what would it cost?". Within 15 minutes you get a Notion push that it replied.
5. Next time the laptop is on, it drafts an answer. Within 15 minutes after that, the draft is in your Gmail **Drafts**, in that thread, and you get a second push. Send it, or delete it.

## 4. Go live

When the test emails look right: in the Apps Script editor pick **goLive** and click **Run**. Test leads are re-queued for real send times (any lead you tested with your own address goes back to **Needs contact** instead).

## Day to day, after setup

You only act on two kinds of notification:

- **"X replied" / "suggested reply is in your Gmail drafts"**: open Gmail, check the draft, fill any `[bracketed]` gaps, press send.
- **"no contact email found"**: add an email in **Contact Email** and set **Outreach Status** to **Queued**, or reach out another way.

Everything else (sending at good times, the nudge, bounces, out-of-office replies, "no thanks") happens on its own.

## Controls

- **Pause one lead:** set its Outreach Status to **Paused**.
- **Change when it sends:** edit **Send At** on the lead.
- **Change the wording:** edit `control-plane/outreach_templates.md` (applies to newly queued leads).
- **Daily limit, sender name, send windows:** the settings block at the top of `Code.gs`.
