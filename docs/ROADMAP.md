# Roadmap

Written January 2027. Platform rules were read from the official documentation linked below on 1 January 2027. They change often, so check the links before relying on a number.

## What was wrong with 0.1.7

| Problem | Where | Effect |
| --- | --- | --- |
| Hides automation from the platforms (patched `navigator.webdriver`, fake browser version, random typing delays) | `utils/stealth_browser.py`, `services/*` | Can get accounts limited or banned |
| Browser started with `--disable-web-security` and `--no-sandbox` while signed in | `utils/stealth_browser.py` | Any page opened in that profile had far fewer protections |
| Saved logins stored in `storage/` in whatever folder you ran it from | `commands/login.py` | Live sessions in plain files, and login "forgotten" in another folder |
| "Published successfully" printed without checking | `services/*` | A failed post looked like a success, with no link |
| Failed steps were skipped and posting carried on | `services/*` | Could publish without the caption or the image |
| `TIKTOK = "facebook"` | `commands/login.py` | TikTok and Facebook were the same option |
| `login -p x` but `post -p X`; unknown names silently ignored | `commands/*` | `post -p x` did nothing and exited as a success |
| One `--media` file only, no alt text | `commands/post.py` | README promised more |
| File picker needs Tk | `utils/file_selector.py` | Crashes at start-up on servers and many Linux installs |
| No exit codes, history, retries, duplicate protection, tests or CI | everywhere | Unsafe to script |
| Release workflow pasted its input into a shell command and published without testing | `.github/workflows/release.yml` | Fragile releases |

## Platforms

| Platform | Official route | Accounts | Approval and cost | Main limits | In this release |
| --- | --- | --- | --- | --- | --- |
| Bluesky | [AT Protocol](https://docs.bsky.app/docs/get-started) | Any | None, free (app password) | 300 characters; images up to 2 MB; MP4 up to 300 MB ([schemas](https://www.npmjs.com/package/@atproto/api)) | API |
| Mastodon | [Statuses](https://docs.joinmastodon.org/methods/statuses/), [media](https://docs.joinmastodon.org/methods/media/) | Any | None, free | Set by [each server](https://docs.joinmastodon.org/entities/Instance/); 30 media uploads per 30 minutes ([limits](https://docs.joinmastodon.org/api/rate-limits/)) | API |
| X | [Create Post](https://docs.x.com/x-api/posts/create-post), [media](https://docs.x.com/x-api/media/quickstart/media-upload-chunked) | Any | Own developer app and prepaid credits: [$0.015 a post, $0.20 with a link](https://docs.x.com/x-api/getting-started/pricing) | 280 weighted characters; 20 photos, 1 GIF or 1 video; 5 MB a photo ([media](https://docs.x.com/x-api/media/quickstart/best-practices)) | API |
| LinkedIn | [Posts API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api) | Personal profile | Own app with the self-serve ["Share on LinkedIn"](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin) product, free | 20 images; MP4 up to 500 MB; 150 requests a day per member; sign in again every [60 days](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow) | API |
| Facebook Pages | [Pages API](https://developers.facebook.com/docs/pages-api/posts) | Pages you manage. Personal profiles have no publishing API | Own Meta app. [Standard Access](https://developers.facebook.com/documentation/development/graph-api/overview/access-levels) covers people with a role on the app | [10 MB a photo](https://developers.facebook.com/docs/graph-api/reference/page/photos/) | API; assisted for personal profiles |
| Threads | [Threads API](https://developers.facebook.com/docs/threads/posts) | Any, added as a tester on your app | Own Meta app; review needed only for other people's accounts | 500 characters; 20 media items; 250 posts a day; media must be at a public web address | API |
| Instagram | [Content publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing) | Professional accounts only | Own Meta app; [Standard Access](https://developers.facebook.com/documentation/instagram-platform/overview) covers your own account | 2,200 characters, 30 hashtags; JPEG only; 100 posts a day; media must be at a public web address | API; assisted for personal accounts |
| YouTube | [videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert) | Any channel | Own Google Cloud project, free, [100 uploads a day](https://developers.google.com/youtube/v3/determine_quota_cost). Uploads from unverified projects are [no longer forced private](https://developers.google.com/youtube/v3/docs/videos) | Title 100, description 5,000 characters | API |
| TikTok | [Content Posting API](https://developers.tiktok.com/doc/content-posting-api-get-started) | Any | Posts stay private until an audit passes, and the [guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines) list "a utility tool to help upload contents to the account(s) you or your team manages" as not acceptable | - | Assisted only |

Notes:

- `docs.bsky.app` could not be opened from the machine this was written on. Bluesky limits come from the schemas in the official `@atproto/api` package (0.35.1), and the video steps from a search of the official tutorial.
- Meta's pages disagree on Instagram's daily limit (100 in one section, 50 in another).
- The LinkedIn pages read do not state the text limit. The tool uses 3,000, which is widely reported.
- The limits for Facebook text (63,206) and photos in a post (10) are also conservative assumptions, not figures from the pages read.

## Alternatives

Based on 2026 comparison articles, many of them written by competitors, so treat them as indications.

| Tool | Praised for | Complaints | Lesson for this tool |
| --- | --- | --- | --- |
| [Buffer](https://thefrontkit.com/blogs/buffer-alternatives-2026) | Simplicity | Price per channel | No per-channel cost; keep the first post easy |
| [Hootsuite](https://planable.io/blog/schedule-social-media-posts/) | Breadth | Price, billing, support | Stay small and clear |
| Typefully | Writing, threads | Few platforms | Good threads and a version per platform |
| [Postiz](https://apaya.com/blog/postiz-alternative) | Open source, AI agent access | Needs Docker and upkeep; connections drop | One install, no server; say clearly when a login needs attention |
| [Mixpost](https://schedpilot.com/postiz-alternative-what-is-the-best/) | Pay once | You run the server; free version is limited | Same |

The complaint that [comes up most](https://planable.io/blog/schedule-social-media-posts/) is posts that fail quietly and accounts that disconnect without warning. That decides the order below.

## Features, ranked

"Done" means built and tested against simulated platforms. Nothing has been published to a real account yet.

| # | Feature | Why | Status |
| --- | --- | --- | --- |
| 1 | Never post twice, with clear "might have been published" handling | One wrong retry is public | Done |
| 2 | One post to several platforms, with a version for each | The reason to use the tool | Done |
| 3 | Preview, checks and `--dry-run` | Mistakes are caught before they are public | Done |
| 4 | History with links, retry for failures | Quiet failures are the top complaint | Done |
| 5 | Scripts and agents: no prompts, `--json`, exit codes | Developers and CI | Done |
| 6 | Drafts, queue and scheduling | Expected everywhere | Done |
| 7 | Threads, several images, video, alt text | Everyday posts need them | Done |
| 8 | Image resizing and conversion, location data removed | Limits differ a lot by platform | Done |
| 9 | Posts in Markdown, batch import from CSV | Write in an editor, keep posts in Git | Done |
| 10 | Several accounts and named groups | Work and personal | Done |
| 11 | Assisted mode | The honest option where there is no official route | Done |
| 12 | Simple results (likes, replies, reposts) | Useful where the API provides them: all but LinkedIn, Threads and TikTok | Done |

## Later

- Link preview cards on Bluesky and LinkedIn (needs the linked page to be fetched).
- LinkedIn company pages (needs LinkedIn's approval).
- Threads results (needs one more permission).
- A full-screen view of the queue. The plain commands cover the same ground, so it ranked below the twelve above.

## Not planned

Anything that avoids bot detection, and bulk following, liking, commenting or direct messages.
