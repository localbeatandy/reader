# My Reader: a free, self-updating RSS reader

GitHub fetches your feeds and newsletters every hour and publishes a password-protected reader page you can open on any device. Nothing to pay for and no server to run.

`feeds.opml` already has your cleaned-up Feedly list: 96 feeds, 37 newsletters and 6 web pages.

---

## Part 1: Get the reader running (about 10 minutes)

1. **Create a GitHub account** at github.com if you don't have one (free).
2. **Create a repository.** Click **+ → New repository**, name it `reader`, choose **Public**, then **Create repository**. (Free GitHub Pages needs a public repo. Your articles are encrypted, so nobody can read them, but your feed *list* is visible in the repo.)
3. **Upload these files.** On the repo page click **uploading an existing file** and drag in everything in this folder, including the hidden `.github` folder (Mac: press Cmd+Shift+. in Finder to show it). Click **Commit changes**.
4. **Set your reader password.** Go to **Settings → Secrets and variables → Actions → New repository secret**. Name: `READER_PASSWORD`. Value: a password you'll type once on each device. **Don't skip this.** Without it, your newsletters are published unencrypted for anyone to read.
5. **Turn on Pages.** **Settings → Pages → Source: GitHub Actions**.
6. **Run it.** **Actions** tab → enable workflows if asked → **Fetch feeds and publish reader → Run workflow**. In a minute or two your reader is live at `https://YOUR-USERNAME.github.io/reader/`. Enter your password, then bookmark it (or "Add to Home Screen" on your phone).

## Part 2: Bring your newsletters over (Gmail)

Your newsletters currently go to Feedly-only email addresses. Instead, they'll go to your Gmail under a label, and the reader picks them up from there.

These steps use **andy@thepotters.us**.

1. **Turn on 2-Step Verification** for andy@thepotters.us, if it isn't already (myaccount.google.com → Security). It's required for the next step. Because thepotters.us is a Google Workspace domain, an admin may also need to allow app passwords (admin.google.com → Security → Authentication → 2-Step Verification) and IMAP (Apps → Google Workspace → Gmail → End User Access).
2. **Create an app password:** myaccount.google.com/apppasswords → name it "Reader" → copy the 16-character password.
3. **Add two more repository secrets** (same place as step 4 above):
   - `GMAIL_USER`: `andy@thepotters.us`
   - `GMAIL_APP_PASSWORD`: the 16-character app password
4. **Make a Gmail filter.** In Gmail, search for `to:(andy+reader@thepotters.us)`, click **Create filter**, then tick **Skip the Inbox** and **Apply the label → New label: `Reader`**.
5. **Re-subscribe each newsletter with `andy+reader@thepotters.us`.** Gmail delivers mail sent to "+anything" to your normal inbox, and the filter routes it to the Reader label.
6. **Newsletters that already come to andy@thepotters.us:** open one, choose **⋮ → Filter messages like these → Create filter**, tick **Skip the Inbox** and **Apply the label: Reader**. No re-subscribing needed.
7. **Newsletters that come to andy@localbeat.com:** in that account, make the same kind of filter but choose **Forward it to** `andy+reader@thepotters.us` (Gmail asks you to confirm the forwarding address once). In most newsletters you change this under "manage subscription" or "update email" in the footer. Substack, Morning Brew, The Athletic and WSJ have it in account settings.

Newsletters land in the folders you had in Feedly. A newsletter is matched by words in its sender line, set by the `match=` part of its line in `feeds.opml`. Anything that doesn't match shows up under **Newsletters** with the sender's name, so nothing gets lost. To change where it goes, edit the match words.

The reader only *reads* your Reader label. It never deletes, moves or marks your email.

---

## Everyday use

| Key | Action |
|---|---|
| `j` / `k` | next / previous article |
| `o` | open the original page |
| `s` | save for later (★) |
| `m` | toggle read/unread |
| `u` | show all / unread only |
| `Shift+A` | mark everything in this view read |
| `/` | search |
| `r` | reload |

- Articles are kept **30 days**. Saved articles stay until you unsave them.
- A red **!** next to a source means its last fetch failed. Hover to see why.
- **Lock** (bottom left) forgets the password on that device.

## Adding or removing sources

Edit `feeds.opml` on GitHub (click the file, then the pencil icon). The comment at the top shows the three kinds of line:

```xml
<outline type="rss"   text="Site name" xmlUrl="https://example.com/feed.xml"/>
<outline type="email" text="Newsletter" match="words in sender|other words"/>
<outline type="page"  text="Site" xmlUrl="https://example.com/news" linkPattern="/stories/"/>
```

Commit, and the reader rebuilds within a couple of minutes.

## Good to know

- **Read/saved status is per device.** It's stored in each browser, not synced like Feedly.
- **GitHub may pause the hourly schedule** after 60 days with no commits to the repo. It emails you first. Click the link, or make any small edit, to keep it running.
- **Web-page sources** (Mountain-Ear, Rocky Mountain PBS, Dartmouth Alumni Magazine, Anthropic News, Claude Blog) show headlines only. Use "Open original" to read the article.
- **Settings** at the top of `build.py`: `KEEP_DAYS` (30) and `MAX_PER_FEED` (50). To use a Gmail label other than `Reader`, add a repository *variable* named `GMAIL_LABEL`.
