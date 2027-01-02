# Valid Social

Write a post once and publish it to your own accounts on several platforms, from your terminal or a script. It uses each platform's official API. Where there is no official route, it prepares everything and you press publish.

[![CI](https://github.com/thevalidcreative/valid-social/actions/workflows/ci.yml/badge.svg)](https://github.com/thevalidcreative/valid-social/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

```console
$ valid-social post "Version 2 is out https://example.com" --to bluesky --to mastodon
✓ bluesky: Published  https://bsky.app/profile/you.bsky.social/post/3k...
✓ mastodon: Published  https://mastodon.social/@you/1129...
```

**Using 0.1.x?** This version works differently. See [Coming from 0.1](#coming-from-01).

## Install

You need Python 3.11 or newer.

```bash
pipx install valid-social
```

`pip install valid-social` works too. To run the code in this repository, clone it and use `pip install .`

## First post

Bluesky is the quickest to set up because there is nothing to register.

```bash
valid-social account add bluesky
valid-social post "Hello from my terminal" --dry-run
valid-social post "Hello from my terminal"
```

You see a preview and confirm before anything is published.

## Platforms

| Platform | How | What you need first |
| --- | --- | --- |
| Bluesky | API | An app password |
| Mastodon | API | Nothing. Works with any server |
| X | API | Your own developer app, with paid credits. X charged $0.015 a post, or $0.20 with a link, in January 2027 |
| LinkedIn profile | API | Your own free app. Connect again every 60 days |
| Threads | API | Your own Meta app. Images and video must already be online |
| Instagram, professional | API | Your own Meta app. Images and video must already be online |
| Facebook Page | API | Your own Meta app |
| YouTube | API | Your own free Google Cloud project |
| TikTok, personal Instagram, personal Facebook | Assisted | Nothing |

**How this was tested:** every API platform is tested against a simulation built from its official documentation. Nothing has been published to a real account yet, so start with a small test post on each platform. Please [report](https://github.com/thevalidcreative/valid-social/issues) anything that differs.

`valid-social platforms` lists the limits. [docs/ROADMAP.md](docs/ROADMAP.md) has the sources.

### Setting up each platform

Run `valid-social account add PLATFORM`. It shows the steps, and asks for what it needs.

<details><summary>Bluesky</summary>

Create an app password at https://bsky.app/settings/app-passwords and enter it with your handle. Video may need a confirmed email address on your account.

</details>
<details><summary>Mastodon</summary>

Enter your server, such as `mastodon.social`, and approve access in the browser.

</details>
<details><summary>X</summary>

1. Create an app at https://console.x.com and buy API credits.
2. In its authentication settings choose **Native App** with **Read and write** access.
3. Add the callback address `http://127.0.0.1:8765/callback`.
4. Enter the OAuth 2.0 Client ID and approve access.

</details>
<details><summary>LinkedIn</summary>

1. Create an app at https://www.linkedin.com/developers/apps. LinkedIn asks you to link it to a company page.
2. Under **Products**, add **Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**.
3. Under **Auth**, add the redirect address `https://localhost:8765/callback`.
4. Enter the Client ID and secret, and approve access. The browser then shows a page that does not load. That is expected: copy its address back into the terminal.

</details>
<details><summary>Threads</summary>

1. Create an app with the Threads use case at https://developers.facebook.com/apps.
2. Under **App roles**, add your account as a **Threads Tester**, then accept the invitation in Threads under Settings, Account, Website permissions.
3. Generate a long-lived access token with `threads_basic` and `threads_content_publish`, and enter it.

</details>
<details><summary>Instagram</summary>

1. Switch to a professional account in the Instagram app.
2. Create a Business app at https://developers.facebook.com/apps and add Instagram.
3. Choose **API setup with Instagram login**, add your account, and generate an access token.

For a personal account: `valid-social account add instagram --assisted`

</details>
<details><summary>Facebook Page</summary>

1. Create a Business app at https://developers.facebook.com/apps and stay its admin.
2. In the [Graph API Explorer](https://developers.facebook.com/tools/explorer), choose your app and add `pages_show_list`, `pages_read_engagement` and `pages_manage_posts`. For video also add `publish_video`.
3. Generate a user access token and approve your Page.
4. Enter the App ID, App secret and token. Only the Page's own token is kept.

</details>
<details><summary>YouTube</summary>

1. Create a project at https://console.cloud.google.com and enable **YouTube Data API v3**.
2. Set up the consent screen as **External** and publish the app. If it stays in **Testing**, Google signs you out every 7 days.
3. Create an OAuth client ID of type **Desktop app**, and enter its ID and secret.

</details>

## Writing posts

```bash
# Several images, each with a description
valid-social post "New prints" -m one.jpg --alt "A red print" -m two.jpg --alt "A blue print"

# A different version for one platform
valid-social post "The long story..." --for x="The short story" --to linkedin --to x

# Turn long text into a thread
valid-social post --file essay.md --to bluesky --split

# YouTube
valid-social post "What the video is about" -m talk.mp4 --title "My talk" --privacy unlisted --to youtube
```

Text, links, image sizes and video are checked against each platform's limits before anything is sent. Images are resized or converted when needed, and location data is removed from photos. Video is converted to MP4 if [ffmpeg](https://ffmpeg.org) is installed.

### Markdown files

```markdown
---
to: [bluesky, mastodon, x]
at: 2027-02-01 09:00
tz: Africa/Lagos
versions:
  x: A shorter version
---
The first post. ![A sunrise](sunrise.jpg)

---

A line with only --- starts the next part of the thread.
```

```bash
valid-social post --file launch.md
```

Text is published as you wrote it. Formatting such as `**bold**` is not converted.

### Many posts at once

```bash
valid-social import posts.csv
valid-social import my-posts/        # a folder of Markdown files
```

CSV columns are `text`, `to`, `at`, `tz`, `media`, `alt`, `title`, `privacy`, and `text_x`, `text_linkedin` and so on for versions. Separate several files or accounts with `|`. Posts with a time are queued, and the others become drafts. If any post has a problem, nothing is imported. Importing the same file twice skips what is already there.

## Drafts and scheduling

```bash
valid-social post "Idea" --draft
valid-social post "Good morning" --at "tomorrow 09:00"
valid-social queue
valid-social run --watch
```

**Something must be running when a post is due.** The queue is on your computer, not on a server. Either leave `valid-social run --watch` open, or let your system call `valid-social run` every few minutes:

- **Linux and macOS:** run `crontab -e` and add `*/5 * * * * /full/path/to/valid-social run`. Find the path with `which valid-social`. Cron may not be able to open your system keychain. If so, use `run --watch`.
- **Windows:** create a task in Task Scheduler that repeats every 5 minutes.

If the computer was off, a post goes out late, but never more than a day late. After that it is marked as missed and waits for you.

## When something goes wrong

Each account has its own result. `valid-social retry 12` tries again only where post 12 failed.

The same content is never published twice to an account unless you add `--again`. If the connection drops at the exact moment of publishing, Bluesky, Mastodon, Threads, Instagram and YouTube can usually be asked what happened. X, LinkedIn and Facebook cannot, so the post is marked **Unclear**: look at your profile, then run `valid-social resolve 12 --published` or `--not-published`.

```bash
valid-social history      # what was published, with links
valid-social show 12      # one post in full
valid-social stats 12     # likes, replies and reposts, where available
valid-social doctor       # check your setup
```

Results are available for Bluesky, Mastodon, X, Instagram, Facebook Pages and YouTube.

## Several accounts

```bash
valid-social account add x --name work-x
valid-social profile set work work-x linkedin
valid-social post "We are hiring" --to work
```

A profile called `default` is used when you leave out `--to`.

## Assisted mode

For TikTok and for personal Instagram and Facebook accounts, the tool checks and converts your files, copies the text, and opens the platform's page. You publish it yourself. Add such an account with `--assisted`, or use `--assist` on any post.

## Scripts and CI

- `--yes` publishes without asking. Without it, a script stops with an error instead of waiting.
- `--json` prints one JSON document and nothing else, errors included.
- `--dry-run` checks everything and sends nothing.

| Exit code | Meaning |
| --- | --- |
| 0 | Worked |
| 1 | Failed |
| 2 | Something in the command or post needs fixing |
| 3 | Worked for some, failed for others |
| 4 | Unclear whether it was published |

Where there is no keychain, give an account as a secret environment variable named `VALID_SOCIAL_ACCOUNT_<NAME>`:

```yaml
- run: valid-social post --file news.md --to news --yes
  env:
    VALID_SOCIAL_ACCOUNT_NEWS: ${{ secrets.NEWS_BLUESKY }}
```

| Platform | Value |
| --- | --- |
| Bluesky | `{"platform": "bluesky", "handle": "you.bsky.social", "app_password": "..."}` |
| Mastodon | `{"platform": "mastodon", "server": "https://mastodon.social", "access_token": "..."}` |
| LinkedIn, Threads, Instagram, Facebook | `{"platform": "linkedin", "access_token": "..."}` |
| YouTube | `{"platform": "youtube", "client_id": "...", "client_secret": "...", "refresh_token": "..."}` |

X is not available this way, because it replaces the login every two hours. Protection against duplicates relies on the history, so on a fresh CI machine it only covers that run. To keep it, point `VALID_SOCIAL_HOME` at a folder you keep between runs.

## Your data

- Logins are stored in your system keychain: macOS Keychain, Windows Credential Manager, or GNOME Keyring or KWallet on Linux. They are never written to files or shown in messages.
- Posts, history and copies of queued media are in one folder on your computer. `valid-social doctor` shows where.
- The tool contacts only the platforms you use. There is no tracking.

## Coming from 0.1

Version 0.1 controlled a browser and tried to look human. That breaks platform rules and can get accounts limited, so it has been removed.

- Connect your accounts again with `valid-social account add`. `login -p PLATFORM` still works and does the same.
- Delete the `storage` folder where you used to run the tool. It holds browser logins. Also sign out of those sessions on each platform. `valid-social doctor`, run from the same folder, tells you if it is there.
- `post -p`, `--caption` and `--media` still work. Scripts must add `--yes`.
- Python 3.11 is now the minimum, and Playwright is no longer needed.
- `hello` and the file picker are gone.

## Contributing

```bash
pip install -e . --group dev
ruff check . && mypy && pytest
```

`--group` needs pip 25.1 or newer. Tests never use the network. To add a platform, follow the note at the top of `valid_social_cli/platforms/base.py`.

This tool publishes a person's own content to their own accounts. Anything that avoids bot detection, or follows, likes, comments or messages in bulk, will not be accepted.

## License

[MIT](LICENSE)

## Author

Made by Ibeh Precious (The Valid Creative).

- This project: [validsocial.thevalidcreative.com](https://validsocial.thevalidcreative.com)
- Portfolio: [thevalidcreative.com](https://www.thevalidcreative.com)
- GitHub: [thevalidcreative](https://github.com/thevalidcreative)
- LinkedIn: [thevalidcreative](https://www.linkedin.com/in/thevalidcreative)
- X: [yovalidcreative](https://x.com/yovalidcreative)
- Email: thevalidcreative@gmail.com
